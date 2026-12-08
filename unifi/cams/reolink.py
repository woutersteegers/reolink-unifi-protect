import argparse
import json
import logging
import os
import tempfile
from pathlib import Path

import aiohttp
import reolinkapi
from yarl import URL

from unifi.cams.base import UnifiCamBase


def add_reolink_sidecar_options(parser):
    parser.add_argument(
        "--ai-sidecar-profile",
        default="main",
        choices=["main", "sub"],
        help="Baichuan stream the boxes are read from. Doorbells carry them on"
        " the main stream only",
    )
    parser.add_argument(
        "--ai-sidecar-path",
        default="/opt/ai-sidecar/index.mjs",
        help="Where the sidecar script lives in the image",
    )
    parser.add_argument(
        "--ai-min-confidence",
        default=0.75,
        type=float,
        help="Ignore AI detections below this confidence (0-1)",
    )
    parser.add_argument(
        "--ai-min-movement",
        default=10,
        type=int,
        help="Suppress boxes until they move this far (0-1000 units;"
        " kills stationary false positives like buildings; 0 disables)",
    )
    parser.add_argument(
        "--ai-movement-box-ratio",
        default=0.25,
        type=float,
        help="Movement must also exceed this fraction of the box's"
        " smaller side, so box-size jitter on large static objects"
        " doesn't count as motion (0 = use --ai-min-movement only)",
    )
    parser.add_argument(
        "--ai-movement-reports",
        default=2,
        type=int,
        help="Consecutive box reports (~0.4s apart) that must show the"
        " movement before a track counts as moving; 1 = no smoothing",
    )
    parser.add_argument(
        "--ai-confidence-overrides",
        default="",
        help="Per-class minimum confidence, e.g. 'animal=0.9' — for"
        " classes the camera misfires on (a person read as dog_cat)",
    )


def reolink_sidecar_command(args, port):
    env = dict(os.environ)
    env.update(
        {
            "CAM_IP": str(args.reolink_ai_host),
            "CAM_USER": str(args.reolink_ai_user),
            "CAM_PASS": str(args.reolink_ai_password),
            "SINK_URL": f"http://127.0.0.1:{port}/detections",
            "PROFILE": args.ai_sidecar_profile,
            "AI_CLASSES": args.ai_classes,
            "AI_MIN_CONFIDENCE": str(args.ai_min_confidence),
            "AI_CONFIDENCE_OVERRIDES": args.ai_confidence_overrides,
            "AI_MIN_MOVEMENT": str(args.ai_min_movement),
            "AI_MOVEMENT_BOX_RATIO": str(args.ai_movement_box_ratio),
            "AI_MOVEMENT_REPORTS": str(args.ai_movement_reports),
        }
    )
    if not args.ai_sidecar_always_on:
        env["STATE_URL"] = f"http://127.0.0.1:{port}/state"
    return ("node", args.ai_sidecar_path), env


def log_reolink_sidecar_line(logger, line: str) -> None:
    if (
        line.startswith(
            ("baichuan login", "stream on", "stream off", "sink post failed")
        )
        or "session ended" in line
    ):
        logger.info(f"AI sidecar: {line}")
    else:
        logger.debug(f"AI sidecar: {line}")


class Reolink(UnifiCamBase):
    def __init__(self, args: argparse.Namespace, logger: logging.Logger) -> None:
        super().__init__(args, logger)
        self.snapshot_dir: str = tempfile.mkdtemp()
        self.motion_in_progress: bool = False
        self.substream = args.substream
        self.cam = reolinkapi.Camera(
            ip=args.ip,
            username=args.username,
            password=args.password,
        )
        self.stream_fps = self.get_stream_info(self.cam)

    @classmethod
    def add_parser(cls, parser: argparse.ArgumentParser) -> None:
        super().add_parser(parser)
        parser.add_argument("--username", "-u", required=True, help="Camera username")
        parser.add_argument("--password", "-p", required=True, help="Camera password")
        parser.add_argument(
            "--channel",
            "-c",
            default=0,
            help="Camera channel (not needed, leaving for possible future)",
        )

        parser.add_argument(
            "--stream",
            "-m",
            default="main",
            type=str,
            choices=["main", "sub"],
            help="Stream profile to use for the higher quality stream",
        )

        parser.add_argument(
            "--substream",
            "-s",
            default="sub",
            type=str,
            choices=["main", "sub"],
            help="Stream profile to use for the lower quality stream",
        )

    def get_stream_info(self, camera) -> tuple[int, int]:
        info = camera.get_recording_encoding()
        return (
            info[0]["value"]["Enc"]["mainStream"]["frameRate"],
            info[0]["value"]["Enc"]["subStream"]["frameRate"],
        )

    async def get_snapshot(self) -> Path:
        img_file = Path(self.snapshot_dir, "screen.jpg")
        url = (
            f"http://{self.args.ip}"
            f"/cgi-bin/api.cgi?cmd=Snap&channel={self.args.channel}"
            f"&rs=6PHVjvf0UntSLbyT&user={self.args.username}"
            f"&password={self.args.password}"
        )
        self.logger.info(f"Grabbing snapshot: {url}")
        await self.fetch_to_file(url, img_file)
        return img_file

    async def run(self) -> None:
        url = (
            f"http://{self.args.ip}"
            f"/api.cgi?cmd=GetMdState&user={self.args.username}"
            f"&password={self.args.password}"
        )
        encoded_url = URL(url, encoded=True)

        body = (
            f'[{{ "cmd":"GetMdState", "param":{{ "channel":{self.args.channel} }} }}]'
        )
        while True:
            self.logger.info(f"Connecting to motion events API: {url}")
            try:
                async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(None)
                ) as session:
                    while True:
                        async with session.post(encoded_url, data=body) as resp:
                            data = await resp.read()

                            try:
                                json_body = json.loads(data)
                                if "value" in json_body[0]:
                                    if json_body[0]["value"]["state"] == 1:
                                        if not self.motion_in_progress:
                                            self.motion_in_progress = True
                                            self.logger.info("Trigger motion start")
                                            await self.trigger_motion_start()
                                    elif json_body[0]["value"]["state"] == 0:
                                        if self.motion_in_progress:
                                            self.motion_in_progress = False
                                            self.logger.info("Trigger motion end")
                                            await self.trigger_motion_stop()
                                else:
                                    self.logger.error(
                                        "Motion API request responded with "
                                        "unexpected JSON, retrying. "
                                        f"JSON: {data}"
                                    )

                            except json.JSONDecodeError as err:
                                self.logger.error(
                                    "Motion API request returned invalid "
                                    "JSON, retrying. "
                                    f"Error: {err}, "
                                    f"Response: {data}"
                                )

            except aiohttp.ClientError as err:
                self.logger.error(f"Motion API request failed, retrying. Error: {err}")

    def _extra_ffmpeg_args(self, stream_index: str) -> str:
        if self._hw_transcoding(stream_index) or self._lo_h265_transcoding(
            stream_index
        ):
            return super()._extra_ffmpeg_args(stream_index)
        if stream_index == "video1":
            fps = self.stream_fps[0]
        else:
            fps = self.stream_fps[1]

        return (
            "-ar 32000 -ac 1 -codec:a aac -b:a 32k -c:v copy -vbsf"
            f' "h264_metadata=tick_rate={fps * 2}"'
        )

    async def get_stream_source(self, stream_index: str) -> str:
        if stream_index == "video1":
            stream = self.args.stream
        else:
            stream = self.args.substream

        return (
            f"rtsp://{self.args.username}:{self.args.password}@{self.args.ip}:554"
            f"//h264Preview_{int(self.args.channel) + 1:02}_{stream}"
        )
