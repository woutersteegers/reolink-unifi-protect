import argparse
import asyncio
import logging
import shlex
import subprocess
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Optional

import aiohttp

from unifi.cams.base import SmartDetectObjectType, UnifiCamBase, jpeg_size
from unifi.cams.reolink import (
    add_reolink_sidecar_options,
    log_reolink_sidecar_line,
    reolink_sidecar_command,
)
from unifi.reolink_isp import ReolinkIsp
from unifi.reolink_light import ReolinkLight
from unifi.reolink_ptz import ReolinkPtz


class RTSPCam(UnifiCamBase):
    REBOOT_COOLDOWN_SEC = 300

    def __init__(self, args: argparse.Namespace, logger: logging.Logger) -> None:
        super().__init__(args, logger)
        self.args = args
        self.event_id = 0
        self.snapshot_dir = tempfile.mkdtemp()
        self.snapshot_stream = None
        self._ai_class_state: dict = {}
        self._ai_active = None
        self._ai_last_event_ts = 0.0
        self.stream_source = dict()
        for i, stream_index in enumerate(["video1", "video2", "video3"]):
            if not i < len(self.args.source):
                i = -1
            self.stream_source[stream_index] = self.args.source[i]
        if not self._http_snapshots():
            self.start_snapshot_stream()

    @classmethod
    def add_parser(cls, parser: argparse.ArgumentParser) -> None:
        super().add_parser(parser)
        parser.add_argument(
            "--source",
            "-s",
            nargs="+",
            required=True,
            help="Source(s) for up to three streams in order of descending quality",
        )
        parser.add_argument(
            "--snapshot-url",
            "-i",
            default=None,
            type=str,
            required=False,
            help="HTTP endpoint to fetch snapshot image from",
        )
        # --- House: bridge the Reolink's ON-CAMERA AI into Protect smart
        # detections. Polls the HTTPS api (GetAiState) and maps
        # people/vehicle/dog_cat alarms to EventSmartDetect
        # person/vehicle/animal — no AI Port needed.
        parser.add_argument(
            "--reolink-ai-host",
            default=None,
            help="Camera IP; enables polling GetAiState over HTTPS",
        )
        parser.add_argument("--reolink-ai-user", default="admin")
        parser.add_argument("--reolink-ai-password", default=None)
        parser.add_argument(
            "--reolink-ai-interval",
            default=1.0,
            type=float,
            help="Seconds between GetAiState polls",
        )
        parser.add_argument(
            "--doorbell",
            action="store_true",
            help="Advertise the camera as a doorbell (featureFlags.doorbell)",
        )
        parser.add_argument(
            "--ptz",
            action="store_true",
            help="Advertise a pan/tilt/zoom camera so Protect shows its PTZ controls",
        )
        parser.add_argument(
            "--ptz-home-preset",
            type=int,
            default=0,
            help="Reolink preset id the camera returns to for Protect's Home View"
            " (0 is the camera's 'default' preset)",
        )
        parser.add_argument(
            "--spotlight",
            action="store_true",
            help="Advertise a spotlight so Protect's light action switches the Reolink's"
            " white LED on for the requested time (needs --reolink-ai-host)",
        )
        parser.add_argument(
            "--spotlight-brightness",
            type=int,
            default=None,
            help="Brightness 0-100 when Protect turns the spotlight on"
            " (default: keep the camera's own setting)",
        )
        parser.add_argument(
            "--spotlight-default-seconds",
            type=int,
            default=15,
            help="How long the spotlight stays on when neither the request nor Protect's"
            " 'turn off after no motion' slider gives a duration",
        )
        parser.add_argument(
            "--speaker",
            action="store_true",
            help="Advertise hasSpeaker and log Protect's talkback audio (experiment)",
        )
        parser.add_argument(
            "--talkback-bridge",
            action="store_true",
            help="Play Protect's talkback audio on the camera speaker (needs --speaker)",
        )
        parser.add_argument(
            "--reolink-push-button",
            action="store_true",
            help="Detect the doorbell button from Baichuan push (port 9000, no HTTPS)"
            " instead of polling GetEvents",
        )
        parser.add_argument(
            "--reolink-push-ai",
            action="store_true",
            help="Drive AI detections (person/vehicle/animal) from Baichuan push"
            " instead of polling GetAiState; implies the push connection",
        )
        parser.add_argument(
            "--reolink-isp",
            action="store_true",
            help="Write Protect's image settings (brightness, contrast, WDR, ...)"
            " to the camera when they change (needs --reolink-ai-host)",
        )
        parser.add_argument(
            "--reolink-reboot",
            action="store_true",
            help="Reboot the Reolink camera when Protect's restart camera is used"
            " (needs --reolink-ai-host)",
        )
        parser.add_argument(
            "--reolink-scheme",
            default="https",
            choices=["https", "http"],
            help="Scheme for the camera's web API on --reolink-ai-host (use http when"
            " the camera's HTTPS is turned off)",
        )
        parser.add_argument(
            "--reolink-snapshot",
            action="store_true",
            help="Fetch snapshots from --reolink-ai-host with a token login instead of"
            " --snapshot-url; works with passwords that break user/password URLs",
        )
        parser.add_argument(
            "--reolink-visitor-poll",
            action="store_true",
            help="Poll GetEvents on --reolink-ai-host for doorbell button presses",
        )
        parser.add_argument(
            "--protect-ring-user",
            default=None,
            help="Local Protect user used to log in and ring on a button press",
        )
        parser.add_argument("--protect-ring-password", default=None)
        parser.add_argument(
            "--reolink-visitor-interval",
            default=1.0,
            type=float,
            help="Seconds between GetEvents visitor polls",
        )
        add_reolink_sidecar_options(parser)

    def start_snapshot_stream(self) -> None:
        if not self.snapshot_stream or self.snapshot_stream.poll() is not None:
            self._stop_snapshot_stream()
            cmd = (
                f"ffmpeg -nostdin -y -re -rtsp_transport {self.args.rtsp_transport} "
                f"-i {shlex.quote(self.args.source[-1])} "
                "-r 1 "
                f"-update 1 {self.snapshot_dir}/screen.jpg"
            )
            # Keep credential-bearing shell commands out of startup logs.
            self.logger.info("Spawning stream for snapshots")
            self.snapshot_stream = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=True,
                start_new_session=True,
            )

    def _reolink_snapshots(self) -> bool:
        return bool(
            getattr(self.args, "reolink_snapshot", False)
            and getattr(self.args, "reolink_ai_host", None)
        )

    def _http_snapshots(self) -> bool:
        """Snapshots are fetched per request, not read from a 4th RTSP session."""
        return bool(
            getattr(self.args, "snapshot_url", None) or self._reolink_snapshots()
        )

    async def _fetch_snapshot(self, dst: Path) -> bool:
        if self._reolink_snapshots():
            return await self._reolink_client().snapshot(dst)
        return await self.fetch_to_file(self.args.snapshot_url, dst)

    def _reolink_scheme(self) -> str:
        return getattr(self.args, "reolink_scheme", None) or "https"

    async def get_snapshot(self) -> Path:
        img_file = Path(self.snapshot_dir, "screen.jpg")
        if self._http_snapshots():
            await self._fetch_snapshot(img_file)
        else:
            self.start_snapshot_stream()
        return img_file

    async def run(self) -> None:
        if self.args.reolink_ai_host and self.args.reolink_visitor_poll:
            self._visitor_task = asyncio.create_task(self._poll_reolink_visitor())
        if self.args.reolink_ai_host and (
            self.args.reolink_push_button or self.args.reolink_push_ai
        ):
            self._push_task = asyncio.create_task(self._push_reolink())

        if self.args.reolink_ai_host and not self.args.reolink_push_ai:
            await self._poll_reolink_ai()
        elif getattr(self, "_push_task", None):
            await self._push_task
        elif getattr(self, "_visitor_task", None):
            await self._visitor_task

    def _camera_sidecar(self, port):
        if self.args.reolink_ai_host:
            return reolink_sidecar_command(self.args, port)
        return None

    def _camera_detection_active(self):
        return self._ai_active is not None

    def _log_sidecar_line(self, line):
        log_reolink_sidecar_line(self.logger, line)

    async def _make_object_crop(self, tracker_id: int, kind: str, coord: list) -> None:
        """Square crop around one detection, from a fresh camera snapshot.

        Announced via smartDetectSnapshots at event stop; Protect fetches
        it by filename and shows it as the event's zoomed thumbnail. The
        crop is square (Protect's isRealCropped requires it) and padded
        around the box so the subject has context.
        """
        fetched = Path(self.snapshot_dir, f"crop_src_{tracker_id}.jpg")
        try:
            if self._http_snapshots():
                if not await self._fetch_snapshot(fetched):
                    return
                src = fetched
            else:
                snap = await self.get_snapshot()
                if not snap.exists():
                    return
                src = snap
            ts_ms = int(round(time.time() * 1000))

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

            fname = f"detect_{tracker_id}.jpg"
            out = Path(self.snapshot_dir, fname)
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
            self._smart_snapshot_files[fname] = out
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
        except Exception:
            self.logger.exception("Failed to build object crop")
        finally:
            # The fetched full frame is only an ffmpeg input; the crop is
            # what Protect asks for. Never touches screen.jpg, which the
            # snapshot-stream path uses as its source instead.
            fetched.unlink(missing_ok=True)

    async def get_video_settings(self) -> dict:
        # Protect owns these values: echo back what it last set, never the camera's.
        return dict(getattr(self, "_isp_state", {}))

    def _reolink_client(self) -> ReolinkIsp:
        if not hasattr(self, "_isp"):
            self._isp = ReolinkIsp(
                self.args.reolink_ai_host,
                self.args.reolink_ai_user,
                self.args.reolink_ai_password,
                self.logger,
                scheme=self._reolink_scheme(),
            )
            self._isp_state = {}
        return self._isp

    async def change_video_settings(self, options) -> None:
        # Protect's "Turn off spotlight after no motion for" slider (5-900 s)
        slider = options.get("spotlightDuration")
        if getattr(self.args, "spotlight", False) and isinstance(slider, int):
            self._spotlight_slider_s = slider
        cnv = options.get("colorNightVision")
        if (
            getattr(self.args, "spotlight", False)
            and self.args.reolink_ai_host
            and cnv in (0, 1, True, False)
        ):
            # Protect's Color Night Vision toggle is the on/off for the camera's own
            # automatic spotlight (applied on every settings push, so Protect wins)
            await self._spotlight_client().set_auto_mode(bool(cnv))
        if not (getattr(self.args, "reolink_isp", False) and self.args.reolink_ai_host):
            return
        client = self._reolink_client()
        self._isp_state.update(options)
        # Reply to Protect now; the camera writes can take seconds.
        self._isp_task = asyncio.create_task(client.apply(dict(options)))

    async def reboot_camera(self) -> None:
        """Protect's "restart camera": reboot the Reolink too, if enabled."""
        if not (
            getattr(self.args, "reolink_reboot", False) and self.args.reolink_ai_host
        ):
            return
        now = time.monotonic()
        last = getattr(self, "_last_reboot", None)
        if last is not None and now - last < self.REBOOT_COOLDOWN_SEC:
            self.logger.info("Ignoring repeated reboot request from Protect")
            return
        self._last_reboot = now
        # Reply now; the camera takes a moment to answer and then goes away.
        self._reboot_task = asyncio.create_task(self._reolink_client().reboot())

    def _reolink_ptz_client(self) -> ReolinkPtz:
        if not hasattr(self, "_ptz"):
            self._ptz = ReolinkPtz(
                self.args.reolink_ai_host,
                self.args.reolink_ai_user,
                self.args.reolink_ai_password,
                self.logger,
                scheme=self._reolink_scheme(),
            )
        return self._ptz

    # Protect's reserved Home View preset slot (PTZ_PRESET_HOME_SLOT in its backend).
    PROTECT_HOME_SLOT = -1

    def _ptz_enabled(self) -> bool:
        return bool(getattr(self.args, "ptz", False) and self.args.reolink_ai_host)

    async def ptz_position(self) -> Optional[dict]:
        # Reolink has no absolute-position readback, but Protect creates its home
        # preset at connect from this reply and crashes ("reading 'pan'") without
        # steps. Report a fixed origin; the home view is the camera's own preset.
        if not self._ptz_enabled():
            return None
        origin = {"pan": 0, "tilt": 0, "zoom": 0}
        return {
            "inDegree": True,
            "inSteps": True,
            "degrees": dict(origin),
            "steps": {**origin, "focus": 0},
        }

    async def ptz_preset(self, payload: dict) -> None:
        if not self._ptz_enabled():
            return
        action = str(payload.get("action", "")).lower()
        item = payload.get("item") or (payload.get("items") or [{}])[0] or {}
        index = payload.get("index", item.get("index"))
        if payload.get("function") == "Home" or (
            action == "go" and index == self.PROTECT_HOME_SLOT
        ):
            await self._reolink_ptz_client().goto_preset(self.args.ptz_home_preset)
        elif action == "go":
            self.logger.info(f"Ignoring goto of Protect preset {index}: not mapped")

    def _spotlight_client(self) -> ReolinkLight:
        light = getattr(self, "_light", None)
        if light is None:
            light = self._light = ReolinkLight(
                self.args.reolink_ai_host,
                self.args.reolink_ai_user,
                self.args.reolink_ai_password,
                self.logger,
                scheme=self._reolink_scheme(),
            )
        return light

    async def spotlight(self, duration_s: int) -> None:
        if not (getattr(self.args, "spotlight", False) and self.args.reolink_ai_host):
            return
        light = self._spotlight_client()
        seconds = duration_s
        if seconds <= 0:  # no duration in the request: Protect's slider, then the flag
            seconds = getattr(self, "_spotlight_slider_s", 0) or (
                self.args.spotlight_default_seconds
            )
        prev = getattr(self, "_light_task", None)
        if prev is not None:
            # A newer request replaces the pending switch-off; wait for the old one to
            # finish its own "off" so it cannot land after the new "on".
            prev.cancel()
            await asyncio.gather(prev, return_exceptions=True)
        self._light_task = asyncio.create_task(self._spotlight_for(light, seconds))

    async def _spotlight_for(self, light: ReolinkLight, seconds: int) -> None:
        try:
            await light.set_spotlight(True, self.args.spotlight_brightness)
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            raise
        finally:
            # Also on cancel (replaced or shutting down): never leave the light on
            await asyncio.shield(light.set_spotlight(False))

    async def continuous_move(self, x: int, y: int, z: int) -> None:
        if not (getattr(self.args, "ptz", False) and self.args.reolink_ai_host):
            return
        # Protect sends a ContinuousMove tick faster than an HTTP round trip to the
        # camera, so cancelling and replacing the in-flight request (the first cut of
        # this) meant no request ever survived long enough to reach the camera. Instead,
        # remember only the latest tick and let one worker drain it: finish the request
        # that's in flight, then immediately send whatever is now the latest tick
        # (including a release's all-zero Stop) rather than waiting for another message.
        self._ptz_pending = (x, y, z)
        prev = getattr(self, "_ptz_task", None)
        if prev is None or prev.done():
            self._ptz_task = asyncio.create_task(self._drain_ptz_moves())

    async def _drain_ptz_moves(self) -> None:
        client = self._reolink_ptz_client()
        while True:
            move = self._ptz_pending
            await client.continuous_move(*move)
            if self._ptz_pending == move:
                return

    async def _push_reolink(self) -> None:
        from reolink_aio.api import Host

        # Never gives up: retries with a doubling cool-off (min..max), reset only after
        # the connection has stayed up for `stable` seconds so a flapping camera is not
        # hammered. Knobs are attributes so tests can shrink them.
        min_delay = getattr(self, "_push_min_delay", 2.0)
        max_delay = getattr(self, "_push_max_delay", 120.0)
        stable = getattr(self, "_push_stable_after", 300.0)
        poll = getattr(self, "_push_watch_interval", 30.0)
        lost_limit = getattr(self, "_push_lost_limit", 120.0)
        loop = asyncio.get_running_loop()
        delay = min_delay
        while True:
            host = None
            connected_at = None
            reason = "connection ended"
            try:
                host = Host(
                    self.args.reolink_ai_host,
                    self.args.reolink_ai_user,
                    self.args.reolink_ai_password,
                    bc_only=True,
                )
                state = {"pressed": False}
                if self.args.reolink_push_ai:
                    # The library only tracks AI states for keys that already exist
                    # (normally created by its HTTP startup, which we skip on purpose).
                    # Pinned to reolink-aio 0.21.18: revisit if it is upgraded.
                    host._ai_detection_states[0] = {
                        "people": False,
                        "vehicle": False,
                        "dog_cat": False,
                    }

                def on_event(host=host, state=state) -> None:
                    if self.args.reolink_push_button:
                        now_pressed = bool(host.visitor_detected(0))
                        if now_pressed and not state["pressed"]:
                            loop.call_soon_threadsafe(
                                lambda: asyncio.ensure_future(self.trigger_ring())
                            )
                        state["pressed"] = now_pressed
                    if self.args.reolink_push_ai:
                        states = {
                            k: bool(host.ai_detected(0, k))
                            for k in ("people", "vehicle", "dog_cat")
                        }
                        loop.call_soon_threadsafe(
                            lambda: asyncio.ensure_future(self._apply_ai_states(states))
                        )

                await host.baichuan.login()
                host.baichuan.register_callback(
                    "unifi-cam-proxy", on_event, cmd_id=33, channel=0
                )
                await host.baichuan.subscribe_events()
                connected_at = time.time()
                self.logger.info(
                    f"Baichuan push connected to {self.args.reolink_ai_host}"
                    f" (button={self.args.reolink_push_button},"
                    f" ai={self.args.reolink_push_ai})"
                )
                lost_since = None
                while True:
                    await asyncio.sleep(poll)
                    await self._expire_stale_ai()
                    if host.baichuan.session_active:
                        lost_since = None
                    else:
                        lost_since = lost_since or time.time()
                        if time.time() - lost_since > lost_limit:
                            raise RuntimeError(f"session lost for >{lost_limit:.0f}s")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                reason = repr(e)
            finally:
                try:
                    if host is not None:
                        await host.baichuan.logout()
                except Exception:
                    pass
            await self._apply_ai_states({}, force_clear=True)
            if connected_at is not None and time.time() - connected_at >= stable:
                delay = min_delay
            self.logger.warning(
                f"Baichuan push down ({reason}); retrying in {delay:.0f}s"
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, max_delay)

    async def _apply_ai_states(self, states: dict, force_clear: bool = False) -> None:
        # Every push event runs this in its own task, and starting an event awaits a
        # camera snapshot and a crop. Without the lock a "clear" arriving during that
        # wait saw no active detection and was dropped, leaving the event open until
        # the 90 s expiry. Serialised, events apply in arrival order.
        lock = self.__dict__.setdefault("_ai_states_lock", asyncio.Lock())
        async with lock:
            await self._apply_ai_states_locked(states, force_clear)

    async def _apply_ai_states_locked(
        self, states: dict, force_clear: bool = False
    ) -> None:
        # Same decision as _poll_reolink_ai, fed by Baichuan push instead of GetAiState.
        classes = [
            ("people", SmartDetectObjectType.PERSON),
            ("vehicle", SmartDetectObjectType.VEHICLE),
            ("dog_cat", SmartDetectObjectType.ANIMAL),
        ]
        now = time.time()
        self._ai_last_event_ts = now
        desired = None
        if not force_clear:
            for key, object_type in classes:
                if (
                    self.smart_detect_enabled is not None
                    and object_type.value not in self.smart_detect_enabled
                ):
                    continue
                if states.get(key):
                    self._ai_class_state[object_type.value] = now
                    if desired is None:
                        desired = object_type
        if time.time() - self._sink_last_ts < 10 and not self._enrich_only():
            self._ai_active = None  # the box sidecar drives events while it is alive
        elif desired and self._ai_active is None:
            self.logger.info(f"Reolink AI (push): {desired.value} detected")
            self._ai_crops_made = set()  # per-event crop bookkeeping starts fresh
            await self.trigger_motion_start(desired)
            self._ai_active = desired
            # Push events carry no coordinates, so crop the same centred box
            # trigger_motion_start announced. Without a per-object crop ds
            # stores no detectedThumbnails and Protect's Person/Animal/Vehicle
            # filters never list the event.
            await self._make_object_crop(
                self.synthetic_tracker_id(), desired.value, self.SYNTHETIC_BOX
            )
        elif desired is None and self._ai_active is not None:
            self.logger.info("Reolink AI (push): clear")
            await self.trigger_motion_stop()
            self._ai_active = None

    async def _expire_stale_ai(self) -> None:
        # Safety net: if the push goes quiet mid-event, never leave motion stuck on.
        if self._ai_active is not None and time.time() - self._ai_last_event_ts > 90:
            self.logger.warning("Reolink AI (push): no events for 90s, clearing")
            await self._apply_ai_states({}, force_clear=True)

    def _reolink_api_url(self, cmd: str) -> str:
        # Credentials are percent-encoded: a password containing &, #, + or %
        # otherwise corrupts the query string and every poll fails to log in.
        query = urllib.parse.urlencode(
            {
                "cmd": cmd,
                "channel": 0,
                "user": self.args.reolink_ai_user,
                "password": self.args.reolink_ai_password,
            }
        )
        host = self.args.reolink_ai_host
        return f"{self._reolink_scheme()}://{host}/cgi-bin/api.cgi?{query}"

    async def _poll_reolink_visitor(self) -> None:
        url = self._reolink_api_url("GetEvents")
        self.logger.info(
            f"Polling Reolink doorbell button on {self.args.reolink_ai_host}"
            f" every {self.args.reolink_visitor_interval}s"
        )
        pressed = False
        async with aiohttp.ClientSession() as session:
            while True:
                try:
                    async with session.get(
                        url, ssl=False, timeout=aiohttp.ClientTimeout(total=5)
                    ) as resp:
                        data = await resp.json(content_type=None)
                    entry = (data[0].get("value", {}) or {}).get("visitor") or {}
                    now_pressed = bool(entry.get("alarm_state"))
                    if now_pressed and not pressed:
                        await self.trigger_ring()
                    pressed = now_pressed
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.logger.warning(
                        f"Reolink visitor poll failed: {self.redact_secrets(str(e))}"
                    )
                await asyncio.sleep(self.args.reolink_visitor_interval)

    async def _poll_reolink_ai(self) -> None:
        url = self._reolink_api_url("GetAiState")
        self.logger.info(
            f"Polling Reolink AI state on {self.args.reolink_ai_host}"
            f" every {self.args.reolink_ai_interval}s"
        )
        # Priority when several classes fire at once; Protect models one
        # active event at a time.
        classes = [
            ("people", SmartDetectObjectType.PERSON),
            ("vehicle", SmartDetectObjectType.VEHICLE),
            ("dog_cat", SmartDetectObjectType.ANIMAL),
        ]
        active: Optional[SmartDetectObjectType] = None
        async with aiohttp.ClientSession() as session:
            while True:
                try:
                    async with session.get(
                        url, ssl=False, timeout=aiohttp.ClientTimeout(total=5)
                    ) as resp:
                        data = await resp.json(content_type=None)
                    value = data[0].get("value", {})
                    desired = None
                    now = time.time()
                    for key, object_type in classes:
                        entry = value.get(key) or {}
                        if (
                            self.smart_detect_enabled is not None
                            and object_type.value not in self.smart_detect_enabled
                        ):
                            continue
                        if entry.get("support") and entry.get("alarm_state"):
                            # CLASS AUTHORITY for the box sink: GetAiState
                            # is the same detector state the Reolink app
                            # labels from (always right in practice); the
                            # Baichuan box wrappers carry no class at all
                            # on this firmware (identical confidence under
                            # every wrapper).
                            self._ai_class_state[object_type.value] = now
                            if desired is None:
                                desired = object_type
                    # While the box sidecar is alive it drives the events;
                    # the poller then only maintains the class states.
                    if time.time() - self._sink_last_ts < 10:
                        active = None
                    elif desired and active is None:
                        self.logger.info(f"Reolink AI: {desired.value} detected")
                        await self.trigger_motion_start(desired)
                        active = desired
                    elif desired is None and active is not None:
                        self.logger.info("Reolink AI: clear")
                        await self.trigger_motion_stop()
                        active = None
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    self.logger.warning(
                        f"Reolink AI poll failed: {self.redact_secrets(str(e))}"
                    )
                await asyncio.sleep(self.args.reolink_ai_interval)

    def _stop_snapshot_stream(self):
        if self.snapshot_stream:
            self.stop_process_group(self.snapshot_stream)
            self.snapshot_stream = None

    async def close(self) -> None:
        self._stop_snapshot_stream()
        await super().close()
        ptz = getattr(self, "_ptz", None)
        if ptz is not None:
            await ptz.close()  # reopened lazily if this instance is reused
        light_task = getattr(self, "_light_task", None)
        if light_task is not None:
            light_task.cancel()
            await asyncio.gather(light_task, return_exceptions=True)  # light off first
        light = getattr(self, "_light", None)
        if light is not None:
            await light.close()
            self._light = None

        # Empty (not remove) the scratch dir: Core reuses this instance
        # across websocket reconnects and run() writes here again.
        for path in Path(self.snapshot_dir).iterdir():
            if path.is_file():
                path.unlink(missing_ok=True)

    async def get_stream_source(self, stream_index: str) -> str:
        return self.stream_source[stream_index]
