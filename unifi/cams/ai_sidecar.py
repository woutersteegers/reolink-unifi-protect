"""Receive and forward AI box reports from a camera source's sidecar."""

import asyncio
import time
from typing import Optional

from aiohttp import web
from websockets.exceptions import ConnectionClosed

from unifi.external_motion import MotionReporter


class CameraAiSidecar:
    AI_CLEAR_AFTER_SEC = 2.5
    MOTION_CLEAR_AFTER_SEC = 5

    def _init_ai_sidecar(self):
        self.sink_runner = None
        self._motion_api_runner = None
        self._sink_last_ts = 0.0
        self._sink_last_boxes_ts = 0.0
        self._ai_active_lead = None
        self._sidecar_task = None
        self._ai_expiry_task = None
        self._ai_report_lock = asyncio.Lock()
        self._ai_event_owner = None
        self._motion_report_lock = asyncio.Lock()
        self._sidecar_motion = MotionReporter(self)
        self._sidecar_motion_session = None
        self._sidecar_motion_seen = 0.0

    @staticmethod
    def _add_ai_sidecar_options(parser):
        parser.add_argument(
            "--http-bind-address",
            default=None,
            help="Bind address for the legacy motion API and standalone AI sink",
        )
        parser.add_argument(
            "--http-api",
            default=0,
            type=int,
            help="Port for the legacy motion HTTP API (default: disabled)",
        )
        parser.add_argument(
            "--ai-sink-port",
            default=0,
            type=int,
            help="Port to receive AI box reports from a standalone sidecar"
            " (defaults to loopback 8099 with --ai-sidecar)",
        )
        parser.add_argument(
            "--ai-sidecar",
            action="store_true",
            help="Run the camera source's bundled AI sidecar",
        )
        parser.add_argument(
            "--ai-sidecar-always-on",
            action="store_true",
            help="Keep the sidecar feed open continuously instead of only during detections",
        )
        parser.add_argument(
            "--ai-classes",
            default="person,vehicle,animal",
            help="Detection classes to forward, in priority order",
        )

    def _camera_sidecar(self, port):
        """Return the command and environment for this camera's bundled sidecar."""
        return None

    def _camera_detection_active(self):
        return False

    async def _handle_sidecar_state(self, request):
        active = self._camera_detection_active() or self._motion_event_ts is not None
        return web.json_response({"active": active})

    async def _handle_ai_settings(self, request):
        if request.query.get("effective") == "1":
            return web.json_response(
                {
                    "objectTypes": self._json_object_types(self.smart_detect_enabled),
                    "zones": self._json_zones(self.smart_detect_zones),
                    "excludeZones": self._json_zones(self.smart_exclude_zones),
                }
            )
        return web.json_response(self.ai_settings)

    @staticmethod
    def _json_object_types(types):
        return None if types is None else sorted(types)

    def _json_zones(self, zones):
        if zones is None:
            return None
        return [
            {
                "id": zone_id,
                "polygon": zone["poly"],
                "objectTypes": self._json_object_types(zone["object_types"]),
            }
            for zone_id, zone in zones.items()
        ]

    async def _reconcile_sidecar_motion(self, desired):
        if self._sidecar_motion_session is not self._session:
            self._sidecar_motion.started.clear()
            self._sidecar_motion_session = self._session
        if self._session is None or self._session.closed:
            return
        started = self._sidecar_motion.started
        for zone in sorted(started.keys() - desired):
            await self._sidecar_motion.edge("stop", zone)
        for zone in sorted(desired - started.keys()):
            await self._sidecar_motion.edge("start", zone)

    async def _handle_sidecar_motion(self, request):
        try:
            payload = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="bad json")
        zones = payload.get("zones") if isinstance(payload, dict) else None
        if not isinstance(zones, list) or any(
            not isinstance(zone, str) for zone in zones
        ):
            raise web.HTTPBadRequest(text="zones must be a list of strings")
        motion = self.ai_settings.get("ChangeSmartMotionSettings", {})
        configured = motion.get("zones")
        allowed = set()
        if motion.get("enable") is True and isinstance(configured, dict):
            allowed = {
                str(key) for key, value in configured.items() if isinstance(value, dict)
            }
        async with self._motion_report_lock:
            self._sidecar_motion_seen = time.monotonic()
            await self._reconcile_sidecar_motion(allowed.intersection(zones))
        return web.Response(text="ok")

    def _owns_ai_event(self):
        return self._ai_event_owner == (self._session, self._motion_event_id)

    async def _expire_ai_events(self):
        while True:
            await asyncio.sleep(0.25)
            try:
                if self._sidecar_motion.started:
                    async with self._motion_report_lock:
                        if (
                            time.monotonic() - self._sidecar_motion_seen
                            >= self.MOTION_CLEAR_AFTER_SEC
                        ):
                            await self._reconcile_sidecar_motion(set())
                if self._ai_event_owner is not None:
                    async with self._ai_report_lock:
                        await self._clear_idle_ai_event()
            except (ConnectionClosed, ConnectionError, RuntimeError):
                self.logger.debug("Sidecar event expiry interrupted by reconnect")

    async def _clear_idle_ai_event(self):
        if not self._motion_event_ts or not self._owns_ai_event():
            self._ai_event_owner = None
        elif time.monotonic() - self._sink_last_boxes_ts >= self.AI_CLEAR_AFTER_SEC:
            await self.trigger_motion_stop()
            self._ai_event_owner = None
            self._ai_active_lead = None

    async def _start_ai_sink(self, host, port):
        self.logger.info(f"AI box sink listening on {port}")
        sink = web.Application()
        sink.add_routes(
            [
                web.post("/detections", self._handle_detections),
                web.get("/state", self._handle_sidecar_state),
            ]
        )
        loopback = host in ("127.0.0.1", "::1", "localhost")
        standalone = loopback and not getattr(self.args, "ai_sidecar", False)
        if loopback:
            sink.add_routes([web.get("/settings", self._handle_ai_settings)])
        if standalone:
            sink.add_routes([web.post("/motion", self._handle_sidecar_motion)])
        self.sink_runner = web.AppRunner(sink)
        await self.sink_runner.setup()
        await web.TCPSite(self.sink_runner, host=host, port=port).start()
        if standalone:
            self._ai_expiry_task = asyncio.create_task(self._expire_ai_events())

    async def _start_http_services(self):
        host = getattr(self.args, "http_bind_address", None)
        port = getattr(self.args, "http_api", 0)
        if port:
            await self._start_motion_api(host, port)
        if getattr(self.args, "ai_sidecar", False):
            await self._start_camera_sidecar()
        port = getattr(self.args, "ai_sink_port", 0)
        if port and self.sink_runner is None:
            await self._start_ai_sink(host, port)

    async def _start_motion_api(self, host, port):
        self.logger.info("Enabling HTTP API on port %s", port)
        app = web.Application()

        async def start_motion(_request):
            await self.trigger_motion_start()
            return web.Response(text="ok")

        async def stop_motion(_request):
            await self.trigger_motion_stop()
            return web.Response(text="ok")

        app.add_routes(
            [
                web.get("/start_motion", start_motion),
                web.get("/stop_motion", stop_motion),
            ]
        )
        self._motion_api_runner = web.AppRunner(app)
        await self._motion_api_runner.setup()
        await web.TCPSite(self._motion_api_runner, host=host, port=port).start()

    async def _start_camera_sidecar(self):
        port = self.args.ai_sink_port or 8099
        sidecar = self._camera_sidecar(port)
        if sidecar is None:
            return
        self.args.ai_sink_port = port
        await self._start_ai_sink("127.0.0.1", port)
        self._sidecar_task = asyncio.create_task(self._supervise_sidecar(*sidecar))

    async def _close_ai_sidecar(self):
        if self._motion_api_runner is not None:
            await self._motion_api_runner.cleanup()
            self._motion_api_runner = None
        if self._ai_expiry_task is not None:
            self._ai_expiry_task.cancel()
            await asyncio.gather(self._ai_expiry_task, return_exceptions=True)
            self._ai_expiry_task = None
            self._ai_event_owner = None
            self._sidecar_motion.started.clear()
        if self._sidecar_task is not None:
            self._sidecar_task.cancel()
            await asyncio.gather(self._sidecar_task, return_exceptions=True)
            self._sidecar_task = None
        if self.sink_runner is not None:
            await self.sink_runner.cleanup()
            self.sink_runner = None

    def _log_sidecar_line(self, line):
        self.logger.debug("AI sidecar: %s", line)

    def _enrich_only(self) -> bool:
        """On-demand sidecar: the camera starts/stops events, boxes only enrich them.

        The sidecar's stream is open only while a detection is in progress, so it must
        never start an event (it is not running yet) or end one (its first reports are
        empty while the stream warms up), and it must not suppress the camera.
        """
        return bool(
            getattr(self.args, "ai_sidecar", False)
            and not getattr(self.args, "ai_sidecar_always_on", False)
        )

    async def _supervise_sidecar(self, command, env) -> None:
        # Retry independently so a sidecar failure does not stop the camera.
        delay = 5.0
        while True:
            started = time.monotonic()
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    *command,
                    env=env,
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

    def _drop_placeholder_crop(self) -> None:
        """Real boxes supersede the centred placeholder crop the push start made."""
        tid = self.synthetic_tracker_id()
        kept = [e for e in self._smart_snapshots if e["trackerID"] != tid]
        if len(kept) == len(self._smart_snapshots):
            return
        self._smart_snapshots = kept
        path = self._smart_snapshot_files.pop(f"detect_{tid}.jpg", None)
        if path is not None:
            path.unlink(missing_ok=True)

    async def _handle_detections(self, request) -> web.Response:
        try:
            data = await request.json()
        except Exception:
            return web.Response(status=400, text="bad json")
        if not isinstance(data, dict):
            return web.Response(status=400, text="expected a JSON object")
        stamp = data.get("frameWallMs")
        if stamp is not None and (type(stamp) is not int or stamp <= 0):
            return web.Response(
                status=400, text="frameWallMs must be epoch milliseconds"
            )
        try:
            await self._receive_ai_boxes(data.get("boxes") or [], frame_wall_ms=stamp)
        except Exception:
            self.logger.exception("Failed to process AI box report")
        return web.Response(text="ok")

    async def _receive_ai_boxes(self, boxes, **kwargs):
        if getattr(self, "_ai_expiry_task", None) is None:
            await self._on_ai_boxes(boxes, **kwargs)
        else:
            async with self._ai_report_lock:
                await self._on_ai_boxes(boxes, **kwargs)

    async def _on_ai_boxes(
        self, boxes: list, *, frame_wall_ms: Optional[int] = None
    ) -> None:
        from unifi.cams.base import SmartDetectObjectType

        standalone = getattr(self, "_ai_expiry_task", None) is not None
        self._sink_last_ts = time.time()
        if self._enrich_only() and not self._motion_event_ts:
            return
        # Record the boxes the detector submitted when diagnosing missed events.
        if boxes and time.time() - getattr(self, "_ai_raw_log_ts", 0) > 1.0:
            self._ai_raw_log_ts = time.time()
            raw = ", ".join(
                f"{b.get('type')}@{int((b.get('confidence') or 0) * 100)}%"
                f"{b.get('coord')}"
                for b in boxes
            )
            self.logger.info(f"AI report: {raw}")
        priority = [c.strip() for c in self.args.ai_classes.split(",") if c.strip()]
        supported = {kind.value for kind in SmartDetectObjectType}

        descriptors = []
        for i, box in enumerate(boxes):
            kind = box.get("type")
            coord = box.get("coord")
            if kind not in supported or not coord or len(coord) != 4:
                continue
            if kind not in priority:
                priority.append(kind)
            confidence = box.get("confidence")
            descriptors.append(
                self.build_smart_descriptor(
                    kind,
                    coord,
                    float(confidence) if confidence is not None else 0.8,
                    box.get("track_id", 9000 + i),
                    zones=box.get("zones"),
                )
            )
        if descriptors:
            self._sink_last_boxes_ts = time.monotonic()
            self._drop_placeholder_crop()
            present = {d["objectType"] for d in descriptors}
            lead = next(t for t in priority if t in present)
            detail = ", ".join(
                f"{d['objectType']}@{d['confidenceLevel']}%" for d in descriptors
            )
            if not self._motion_event_ts:
                self.logger.info(f"AI boxes: {detail} — starting smart event")
                self._ai_crops_made = set()
                await self.trigger_motion_start(
                    SmartDetectObjectType(lead),
                    descriptors=descriptors,
                    frame_wall_ms=frame_wall_ms,
                )
                self._ai_active_lead = lead
                if standalone:
                    self._ai_event_owner = (self._session, self._motion_event_id)
            elif (
                not self._enrich_only()
                and self._ai_active_lead
                and (not standalone or self._owns_ai_event())
                and lead in priority
                and priority.index(lead) < priority.index(self._ai_active_lead)
            ):
                # A higher-priority class appeared (e.g. the camera first
                # misread a person as an animal, then recognized them):
                # retype by restarting the event under the better class.
                self.logger.info(
                    f"AI class upgrade {self._ai_active_lead} -> {lead}"
                    f" ({detail}) — retyping event"
                )
                saved_crops = list(self._smart_snapshots)
                await self.trigger_motion_stop()
                await self.trigger_motion_start(
                    SmartDetectObjectType(lead),
                    descriptors=descriptors,
                    frame_wall_ms=frame_wall_ms,
                )
                # Carry the crops over to the retyped event.
                self._smart_snapshots = saved_crops
                self._ai_active_lead = lead
                if standalone:
                    self._ai_event_owner = (self._session, self._motion_event_id)
            else:
                await self.trigger_motion_update(
                    descriptors, frame_wall_ms=frame_wall_ms
                )
            if make_crop := getattr(self, "_make_object_crop", None):
                made = getattr(self, "_ai_crops_made", None)
                if made is None:
                    made = self._ai_crops_made = set()
                for d in descriptors:
                    if d["trackerID"] not in made:
                        made.add(d["trackerID"])
                        asyncio.create_task(
                            make_crop(d["trackerID"], d["objectType"], d["coord"])
                        )
        elif standalone:
            await self._clear_idle_ai_event()
        elif (
            self._motion_event_ts
            and not self._enrich_only()
            and time.monotonic() - getattr(self, "_sink_last_boxes_ts", 0)
            > self.AI_CLEAR_AFTER_SEC
        ):
            self.logger.info("AI boxes clear — ending smart event")
            await self.trigger_motion_stop()
            self._ai_active_lead = None
