"""Shared detection reporting for camera inputs."""

import asyncio
import json
import secrets
import time
import urllib.parse
from collections import deque
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Optional

import aiohttp
from aiohttp import web

from unifi.clock_sync import FRAME, MAX_MATCH_ERROR_US
from unifi.external_motion import MotionReporter


RTP_TIMING_STARTUP_SECONDS = 10
MAX_FRAME_AGE = 3


STREAM_SLOTS = {
    "high": "video1",
    "medium": "video2",
    "low": "video3",
}


def detector_zones(settings):
    def entries(zones):
        if not isinstance(zones, dict):
            return []
        return [{**zone, "id": str(key)} for key, zone in zones.items() if isinstance(zone, dict)]

    motion = settings.get("ChangeSmartMotionSettings", {})
    smart = settings.get("ChangeSmartDetectSettings", {})
    return {"motion": entries(motion.get("zones")), "smart": entries(smart.get("zones")),
            "smartExclude": entries(smart.get("excludeZones"))}


class RecordingRtpClock(asyncio.DatagramProtocol):
    def __init__(self):
        self.session = None
        self.anchor_deadline = None
        self.frames = deque(maxlen=256)
        self.changed = asyncio.Event()
        self.last_report = None
        self.last_timed_frame = None
        self.transport = None

    async def start(self):
        await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: self, local_addr=("127.0.0.1", 0),
        )

    def connection_made(self, transport):
        self.transport = transport
        self.port = transport.get_extra_info("sockname")[1]

    def reset(self, session=None):
        self.session = session
        self.anchor_deadline = None if session is None else time.monotonic() + RTP_TIMING_STARTUP_SECONDS
        self.frames.clear()
        self.last_report = self.last_timed_frame = None
        self.changed.set()

    def begin(self, *, timing_supported=True):
        self.reset(secrets.token_bytes(16))
        if not timing_supported:
            self.anchor_deadline = time.monotonic()
        return self.port, self.session.hex()

    @property
    def ready(self):
        return self.last_timed_frame is not None and time.monotonic() - self.last_timed_frame <= MAX_FRAME_AGE

    @property
    def timing_unavailable(self):
        return not self.ready and (
            self.last_timed_frame is not None
            or (self.anchor_deadline is not None and time.monotonic() >= self.anchor_deadline)
        )

    def close(self):
        self.reset()
        if self.transport is not None:
            self.transport.close()
            self.transport = None

    def datagram_received(self, data, _addr):
        if len(data) != FRAME.size or data[:16] != self.session:
            return
        _, capture_us, wall_ms = FRAME.unpack(data)
        self.last_timed_frame = time.monotonic()
        self.frames.append((capture_us, wall_ms, self.last_timed_frame))
        self.changed.set()

    async def match(self, session, capture_us):
        try:
            async with asyncio.timeout(0.4):
                while self.session is not None and self.session.hex() == session:
                    now = time.monotonic()
                    matches = [
                        wall_ms for stamp, wall_ms, seen in self.frames
                        if abs(stamp - capture_us) <= MAX_MATCH_ERROR_US
                        and now - seen <= MAX_FRAME_AGE
                    ]
                    if matches:
                        if len(matches) != 1:
                            return None
                        wall_ms = matches[0]
                        if self.last_report is not None and wall_ms <= self.last_report:
                            return None
                        self.last_report = wall_ms
                        return wall_ms
                    self.changed.clear()
                    await self.changed.wait()
        except TimeoutError:
            pass
        return None


class DetectionSink:
    EXTERNAL_BOX_EXPIRY_SECONDS = 2.5

    def _init_detection_sink(self):
        self.sink_runner = None
        self._sidecar_task = None
        self._recording_clock = None
        self._detector_settings = {}
        self._external_motion = MotionReporter(self)
        self._external_motion_session = None
        self._external_motion_lock = asyncio.Lock()
        self._external_motion_seen = 0.0
        self._external_motion_watch = None
        self._external_detection_lock = asyncio.Lock()
        self._external_detection_watch = None
        self._external_boxes_seen = 0.0
        self._box_event_lead = None
        self._external_crops = set()
        self._external_crop_event = None

    @staticmethod
    def _add_detection_options(parser):
        parser.add_argument("--detector", choices=("builtin", "external"),
                            help="Use a bundled or independently managed AI sidecar")
        parser.add_argument("--detector-events", choices=("detect", "enrich"),
                            help="Let the sidecar own events or add boxes to camera events")
        parser.add_argument("--ai-sidecar", action="store_true",
                            help="Use the bundled camera sidecar (alias for --detector builtin)")
        parser.add_argument(
            "--external-detector", action="store_true",
            help="Expose Protect settings on the loopback AI sink (--ai-sink-port)",
        )
        parser.add_argument(
            "--detector-thumbnail-port",
            type=int,
            choices=range(1, 65536),
            metavar="PORT",
            help="Read detection frame images from a configured loopback detector port",
        )
        parser.add_argument(
            "--detector-capabilities-port",
            type=int,
            choices=range(1, 65536),
            metavar="PORT",
            help="Read external detector capabilities from GET /capabilities on loopback",
        )
        parser.add_argument(
            "--ai-sink-port",
            default=0,
            type=int,
            help="Port to receive AI box reports from a standalone sidecar"
            " (defaults to loopback 8099 with --ai-sidecar)",
        )
        parser.add_argument(
            "--ai-classes",
            default="person,vehicle,animal",
            help="Detection classes to forward, in priority order",
        )

    def _detector_provider(self):
        provider = getattr(self.args, "detector", None)
        if provider is None:
            if getattr(self.args, "external_detector", False):
                return "external"
            if getattr(self.args, "ai_sidecar", False):
                return "builtin"
        return provider

    def _enrich_only(self):
        mode = getattr(self.args, "detector_events", None)
        if mode is not None:
            return mode == "enrich"
        return self._detector_provider() == "builtin" and not getattr(self.args, "ai_sidecar_always_on", False)

    def _detector_owns_events(self):
        # The explicit CLI opts into exclusive ownership. Keep legacy flags' event routing.
        return (
            getattr(self.args, "detector", None) is not None
            or getattr(self.args, "detector_events", None) is not None
        ) and self._detector_provider() is not None and not self._enrich_only()

    def _bundled_sidecar(self):
        return None

    def _start_managed_sidecar(self):
        if self._detector_provider() == "builtin" and (sidecar := self._bundled_sidecar()):
            self._sidecar_task = asyncio.create_task(self._supervise_sidecar(*sidecar))

    async def _stop_managed_sidecar(self):
        if self._sidecar_task is not None:
            self._sidecar_task.cancel()
            await asyncio.gather(self._sidecar_task, return_exceptions=True)
            self._sidecar_task = None

    async def _handle_sidecar_state(self, request):
        active = getattr(self, "_ai_active", None) is not None or getattr(self, "_motion_event_ts", None) is not None
        return web.json_response({"active": active})

    def _log_sidecar_line(self, line: str) -> None:
        if (
            line.startswith(
                ("baichuan login", "stream on", "stream off", "sink post failed")
            )
            or "session ended" in line
        ):
            self.logger.info(f"AI sidecar: {line}")
        else:
            self.logger.debug(f"AI sidecar: {line}")

    async def _supervise_sidecar(self, command, env) -> None:
        # The supervisor retries independently of the camera connection.
        delay = 5.0
        while True:
            started = time.monotonic()
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    *command, env=env,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                self.logger.info(f"AI sidecar started (pid {proc.pid})")
                async for raw in proc.stdout:
                    self._log_sidecar_line(raw.decode(errors="replace").rstrip())
                self.logger.warning(f"AI sidecar exited (rc={await proc.wait()})")
            except asyncio.CancelledError:
                if proc is not None and proc.returncode is None:
                    proc.terminate()
                raise
            except Exception as exc:  # noqa: BLE001
                self.logger.warning(f"AI sidecar could not run: {exc}")
            if time.monotonic() - started > 60:
                delay = 5.0
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60.0)

    def _uses_external_box_handler(self):
        provider = self._detector_provider()
        return provider == "external" or (provider == "builtin" and not hasattr(self, "_handle_stock_boxes"))

    def _start_external_detector_watchers(self):
        self._external_motion_watch = asyncio.create_task(self._expire_external_motion())
        if self._uses_external_box_handler():
            self._external_detection_watch = asyncio.create_task(self._expire_external_detections())

    async def _stop_external_detector_watchers(self):
        watchers = [task for task in (self._external_motion_watch, self._external_detection_watch)
                    if task is not None]
        for task in watchers:
            task.cancel()
        await asyncio.gather(*watchers, return_exceptions=True)
        self._external_motion_watch = self._external_detection_watch = None
        self._external_motion.started.clear()
        self._detector_settings.clear()
        self._box_event_lead = None
        self._external_crops.clear()

    async def _handle_detector_settings(self, request):
        if not self._detector_settings:
            return web.json_response({})
        return web.json_response({**self._detector_settings, "zones": detector_zones(self._detector_settings)})

    async def _reconcile_external_motion(self, desired):
        if self._external_motion_session is not self._session:
            self._external_motion.started.clear()
            self._external_motion_session = self._session
        if self._session is None or getattr(self._session, "closed", False):
            return
        for zone in sorted(self._external_motion.started.keys() - desired):
            await self._external_motion.edge("stop", zone)
        for zone in sorted(desired - self._external_motion.started.keys()):
            await self._external_motion.edge("start", zone)

    async def _handle_external_motion(self, request):
        data = await request.json()
        zones = data.get("zones") if isinstance(data, dict) else None
        if not isinstance(zones, list) or not all(isinstance(zone, str) for zone in zones):
            raise web.HTTPBadRequest(text="zones must be a list of strings")
        if self._enrich_only():
            return web.Response(text="ok")
        async with self._external_motion_lock:
            self._external_motion_seen = time.monotonic()
            motion = self._detector_settings.get("ChangeSmartMotionSettings", {})
            allowed = {zone["id"] for zone in detector_zones(self._detector_settings)["motion"]}
            desired = set(zones).intersection(allowed) if motion.get("enable") is True else set()
            await self._reconcile_external_motion(desired)
        return web.Response(text="ok")

    async def _expire_external_motion(self):
        while True:
            await asyncio.sleep(1)
            async with self._external_motion_lock:
                if time.monotonic() - self._external_motion_seen > 5:
                    try:
                        await self._reconcile_external_motion(set())
                    except (ConnectionError, RuntimeError):
                        self.logger.debug("External motion interrupted by reconnect")

    async def _expire_external_detections(self):
        while True:
            await asyncio.sleep(0.25)
            async with self._external_detection_lock:
                if self._box_event_lead and self._motion_event_ts:
                    try:
                        await self._expire_external_box_event()
                    except (ConnectionError, RuntimeError):
                        self.logger.debug("External detection expiry interrupted by reconnect")

    async def _fetch_detector_capabilities(self, port: int) -> dict:
        from unifi.cams.base import SmartDetectObjectType

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=1)) as session:
                async with session.get(
                    f"http://127.0.0.1:{port}/capabilities", allow_redirects=False
                ) as response:
                    response.raise_for_status()
                    if response.status != 200:
                        return {}
                    try:
                        await response.content.readexactly(4097)
                    except asyncio.IncompleteReadError as end:
                        data = json.loads(end.partial)
                    else:
                        return {}
            motion = data["motion"]
            objects = data["objectTypes"]
            audio = data["audioTypes"]
            supported_types = {category.value for category in SmartDetectObjectType}
            if (type(motion) is not bool or not isinstance(objects, list)
                or any(not isinstance(kind, str) or kind not in supported_types for kind in objects)
                or not isinstance(audio, list)
                or any(not isinstance(kind, str) for kind in audio)):
                return {}
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError):
            return {}
        object_types = list(dict.fromkeys(objects))
        return {
            "motionDetect": ["enhanced"] if motion else [],
            "hasMotionZones": motion,
            "smartDetect": object_types,
            "smartDetectTypes": object_types,
            "hasSmartDetect": bool(object_types),
            # The external reporting API currently handles motion and boxes.
            "smartDetectAudioTypes": [],
        }

    async def _external_detector_flags(self):
        port = getattr(self.args, "detector_capabilities_port", None)
        if port and self._detector_provider() is not None:
            if not hasattr(self, "_detector_capabilities"):
                self._detector_capabilities = await self._fetch_detector_capabilities(port)
            return self._detector_capabilities
        return {}

    async def _start_ai_sink(self, host, routes, *, handler_cancellation=False):
        app = web.Application()
        app.add_routes([web.post("/detections", self._handle_detections), *routes])
        self.sink_runner = web.AppRunner(app, handler_cancellation=handler_cancellation)
        await self.sink_runner.setup()
        await web.TCPSite(self.sink_runner, host=host, port=self.args.ai_sink_port).start()

    async def _close_ai_sink(self):
        if self.sink_runner is not None:
            await self.sink_runner.cleanup()
            self.sink_runner = None

    async def start_detector(self):
        provider = self._detector_provider()
        selected = {provider}
        if getattr(self.args, "ai_sidecar", False):
            selected.add("builtin")
        if getattr(self.args, "external_detector", False):
            selected.add("external")
        if len(selected) > 1:
            raise ValueError("choose either a bundled or an external detector")
        if provider == "builtin":
            if not self.args.ai_sink_port:
                self.args.ai_sink_port = 8099
            if self._bundled_sidecar() is None:
                raise ValueError("this camera configuration has no bundled detector")
        elif not self.args.ai_sink_port:
            raise ValueError("an external detector requires --ai-sink-port")
        # Existing Reolink sidecars use arrival time and leave the recording command alone.
        if provider == "external":
            self._recording_clock = RecordingRtpClock()
            await self._recording_clock.start()
        await self._start_ai_sink("127.0.0.1", [
            web.get("/state", self._handle_sidecar_state),
            web.get("/settings", self._handle_detector_settings),
            web.get("/streams", self._handle_detector_streams, allow_head=False),
            web.post("/motion", self._handle_external_motion),
        ], handler_cancellation=True)

    async def close_detector(self):
        await self._close_ai_sink()
        if self._recording_clock is not None:
            self._recording_clock.close()
            self._recording_clock = None

    async def _handle_detector_streams(self, _request):
        profile = getattr(self, "_stream_profile", None)
        streams = {}
        for quality, slot in STREAM_SLOTS.items():
            if profile is not None and profile.get(slot) is None:
                continue
            try:
                source = await self.get_stream_source(slot)
                if not isinstance(source, str):
                    continue
                url = urllib.parse.urlsplit(source)
            except (KeyError, ValueError):
                continue
            if url.scheme in ("rtsp", "rtsps") and url.hostname is not None:
                streams[quality] = source
        if streams.get("medium") == streams.get("low"):
            streams.pop("medium", None)

        clock = self._recording_clock
        session = None
        timing = "starting" if self._detector_provider() == "external" else "unavailable"
        if clock is not None and clock.session is not None:
            if clock.ready:
                session = clock.session.hex()
                timing = "ready"
            elif clock.timing_unavailable:
                timing = "unavailable"
        return web.json_response(
            {"recordingSession": session, "timing": timing, "streams": streams},
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_detections(self, request) -> web.Response:
        arrival_ms = time.time_ns() // 1_000_000
        try:
            data = await request.json()
        except Exception:
            return web.Response(status=400, text="bad json")
        if not isinstance(data, dict):
            return web.Response(status=400, text="expected a JSON object")
        external = self._uses_external_box_handler()
        if external and "frameWallMs" in data:
            return web.Response(status=400, text="frameWallMs is assigned by the proxy")
        boxes = data.get("boxes") or []
        exact_timing = "recordingSession" in data or "captureTimeUs" in data
        if boxes and exact_timing:
            session, capture_us = data.get("recordingSession"), data.get("captureTimeUs")
            if (not isinstance(session, str) or len(session) != 32
                    or type(capture_us) is not int or not 0 < capture_us < (1 << 53)):
                return web.Response(status=400, text="invalid recording session or capture time")
            if not external:
                return web.Response(status=204, headers={"X-Detection-Outcome": "unmatched_frame"})
        if not external:
            return await self._handle_stock_boxes(boxes, data.get("frameWallMs"))

        reference = data.get("frameReadNs")
        if reference is not None and (type(reference) is not int or not 0 < reference < 10**20):
            return web.Response(status=400, text="invalid frameReadNs")
        stamp = None
        outcome = "processed"
        if boxes:
            if not isinstance(boxes, list) or any(not isinstance(box, dict) for box in boxes):
                return web.Response(status=400, text="external boxes must be a list of objects")
            for box in boxes:
                zones = box.get("zones", ["1"])
                if not isinstance(zones, list) or not zones:
                    return web.Response(status=400, text="each box must include a nonempty zone list")
                if any(type(zone) not in (str, int) or len(str(zone)) > 10
                       or not str(zone).isascii() or not str(zone).isdecimal() for zone in zones):
                    return web.Response(status=400, text="invalid smart detection zone ID")
            boxes = [{**box, "zones": list(dict.fromkeys(map(str, box["zones"])))}
                     if "zones" in box else box for box in boxes]

        try:
            async with self._external_detection_lock:
                if boxes and exact_timing:
                    if self._recording_clock is not None:
                        stamp = await self._recording_clock.match(session, capture_us)
                    if stamp is None:
                        return web.Response(status=204, headers={"X-Detection-Outcome": "unmatched_frame"})
                    outcome = "matched_frame"
                elif boxes:
                    stamp = arrival_ms
                    outcome = "arrival_time"
                await self._on_external_boxes(boxes, frame_wall_ms=stamp, snapshot_reference=reference)
        except Exception:
            self.logger.exception("Failed to process AI box report")
            return web.Response(status=500, text="Failed to process detection report")
        return web.Response(text="ok", headers={"X-Detection-Outcome": outcome})

    async def _on_external_boxes(
        self, boxes: list, *, frame_wall_ms: Optional[int] = None,
        snapshot_reference: Optional[int] = None,
    ) -> None:
        enrich = self._enrich_only()
        if enrich and (not self._motion_event_ts or not self._motion_object_type):
            return
        priority, descriptors = self._normalize_boxes(boxes)
        if not descriptors:
            await self._expire_external_box_event()
            return

        self._external_boxes_seen = time.monotonic()
        if not self._motion_event_ts or (enrich and self._external_crop_event != self._motion_event_id):
            self._external_crops.clear()
            self._external_crop_event = self._motion_event_id
        await self._apply_box_descriptors(
            descriptors, priority, frame_wall_ms=frame_wall_ms,
            snapshot_fetch=partial(self._fetch_detector_frame, snapshot_reference), allow_upgrade=not enrich,
        )

        if snapshot_reference is not None:
            self._schedule_box_crops(
                descriptors, self._external_crops, self._spawn_request, self._make_external_crop,
                snapshot_reference, frame_wall_ms, self._motion_event_id,
            )

    async def _expire_external_box_event(self):
        if (not self._enrich_only() and self._box_event_lead and self._motion_event_ts
                and time.monotonic() - self._external_boxes_seen >= self.EXTERNAL_BOX_EXPIRY_SECONDS):
            await self.trigger_motion_stop(from_sidecar=True)
            self._box_event_lead = None

    async def _fetch_detector_frame(self, reference, destination):
        port = getattr(self.args, "detector_thumbnail_port", None)
        if port is None or reference is None:
            return False
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=1)) as session:
                url = f"http://127.0.0.1:{port}/frame/{reference}"
                async with session.get(url, allow_redirects=False) as response:
                    if response.status != 200 or response.content_type != "image/jpeg":
                        return False
                    limit = 4 * 1024 * 1024
                    image = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        image.extend(chunk)
                        if len(image) > limit:
                            return False
                    if not image.startswith(b"\xff\xd8") or not image.endswith(b"\xff\xd9"):
                        return False
                    destination.write_bytes(image)
                    return True
        except (aiohttp.ClientError, TimeoutError, OSError):
            return False

    async def _make_external_crop(self, tracker, kind, coord, reference, frame_wall_ms, event_id):
        try:
            with TemporaryDirectory(prefix="detector-frame-", dir=self.snapshot_dir) as directory:
                source = Path(directory) / "frame.jpg"
                if await self._fetch_detector_frame(reference, source):
                    await self._save_object_crop(source, tracker, kind, coord, frame_wall_ms, event_id=event_id)
        except Exception:
            self.logger.exception("Failed to build external detection crop")
