import argparse
import asyncio
import logging
import signal
import sys
from pathlib import Path
from shutil import which

import coloredlogs

# House: pyunifiprotect was renamed to uiprotect and dropped from PyPI for
# Python 3.12+; uiprotect is the maintained drop-in (same ProtectApiClient).
from uiprotect import ProtectApiClient

from unifi import fw_state
from unifi.camera_features import parse_camera_features
from unifi.cams import (
    DahuaCam,
    FrigateCam,
    HikvisionCam,
    Reolink,
    ReolinkNVRCam,
    RTSPCam,
)
from unifi.click_adopt import wait_for_token
from unifi.core import Core
from unifi.version import __version__

CAMS = {
    "amcrest": DahuaCam,
    "dahua": DahuaCam,
    "frigate": FrigateCam,
    "hikvision": HikvisionCam,
    "lorex": DahuaCam,
    "reolink": Reolink,
    "reolink_nvr": ReolinkNVRCam,
    "rtsp": RTSPCam,
}


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--host", "-H", required=True, help="NVR ip address and port")
    parser.add_argument("--nvr-username", required=False, help="NVR username")
    parser.add_argument("--nvr-password", required=False, help="NVR password")
    parser.add_argument(
        "--camera-features",
        type=parse_camera_features,
        metavar="JSON",
        help="Override camera hardware capabilities advertised to Protect",
    )
    parser.add_argument(
        "--cert",
        "-c",
        required=True,
        default="client.pem",
        help="Client PEM path (created on first click-to-adopt when missing)",
    )
    adoption = parser.add_mutually_exclusive_group()
    adoption.add_argument(
        "--token", "-t", required=False, default=None, help="Adoption token"
    )
    adoption.add_argument(
        "--click-to-adopt",
        type=Path,
        metavar="TOKEN_FILE",
        help="Wait for Adopt in Protect and save the issued token to this private file",
    )
    parser.add_argument("--mac", "-m", default="AABBCCDDEEFF", help="MAC address")
    parser.add_argument(
        "--ip",
        "-i",
        default="192.168.1.10",
        help="Camera IP advertised to Protect. Also used as the source with --bind-source.",
    )
    parser.add_argument(
        "--bind-source",
        action="store_true",
        help="Bind outgoing Protect WebSocket control and FLV video connections to --ip",
    )
    parser.add_argument(
        "--name",
        "-n",
        default="unifi-cam-proxy",
        help="Name of camera (only works for UFV)",
    )
    parser.add_argument(
        "--model",
        default="UVC G3",
        choices=[
            "UVC",
            "UVC AI 360",
            "UVC AI Bullet",
            "UVC AI THETA",
            "UVC AI DSLR",
            "UVC Pro",
            "UVC Dome",
            "UVC Micro",
            "UVC G3",
            "UVC G3 Battery",
            "UVC G3 Dome",
            "UVC G3 Micro",
            "UVC G3 Mini",
            "UVC G3 Instant",
            "UVC G3 Pro",
            "UVC G3 Flex",
            "UVC G4 Bullet",
            "UVC G4 Pro",
            "UVC G4 PTZ",
            "UVC G4 Doorbell",
            "UVC G4 Doorbell Pro",
            "UVC G4 Doorbell Pro PoE",
            "UVC G4 Dome",
            "UVC G4 Instant",
            "UVC G5 Bullet",
            "UVC G5 Dome",
            "UVC G5 Flex",
            "UVC G5 Pro",
            "UVC Doorbell Lite",
            "AFi VC",
            "Vision Pro",
        ],
        help="Hardware model to identify as",
    )
    parser.add_argument(
        "--fw-version",
        "-f",
        default="UVC.S2L.v4.23.8.67.0eba6e3.200526.1046",
        help="Firmware version to initiate connection with",
    )
    parser.add_argument(
        "--fw-state-file",
        type=Path,
        metavar="FILE",
        help=(
            "Remember the firmware version adopted from a Protect update push"
            " in this file, and start with it when it is newer than"
            " --fw-version (the directory must exist and be writable)"
        ),
    )
    # House: Protect >=3.0 stopped copying `model` from the hello into the
    # camera record; model recognition keys on the numeric sysid (+ platform,
    # firmwareBuild, and the hex `camera-model` WSS header). When --sysid is
    # set, the full identity is sent and --fw-version should be the SHORT
    # form (e.g. "5.3.95").
    parser.add_argument(
        "--sysid",
        default=None,
        help="Hex system id of the emulated model (e.g. 0xa598 = UVC G5 Pro)",
    )
    parser.add_argument(
        "--platform",
        default=None,
        help="Camera platform code matching --sysid (e.g. sav837gw)",
    )
    parser.add_argument(
        "--guid",
        default=None,
        help=(
            "GUID Ubiquiti's fingerprint database lists for --sysid (see"
            " static.ui.com/fingerprint/ui/public.json). Protect looks the device"
            " icon up by it; a random one gets the generic UniFi logo."
        ),
    )
    parser.add_argument(
        "--fw-build",
        default=None,
        help="firmwareBuild string (e.g. 148b9a3.260612.645)",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true", help="increase output verbosity"
    )

    sp = parser.add_subparsers(
        help="Camera implementations",
        dest="impl",
        required=True,
    )
    for name, impl in CAMS.items():
        subparser = sp.add_parser(name)
        impl.add_parser(subparser)
    return parser.parse_args()


async def generate_token(args, logger):
    try:
        protect = ProtectApiClient(
            args.host, 443, args.nvr_username, args.nvr_password, verify_ssl=False
        )
        await protect.update()
        response = await protect.api_request("cameras/manage-payload")
        return response["mgmt"]["token"]
    except Exception:
        logger.exception(
            "Could not automatically fetch token, please see docs at"
            " https://unifi-cam-proxy.com/"
        )
        return None
    finally:
        await protect.close_session()


async def run():
    args = parse_args()
    klass = CAMS[args.impl]

    core_logger = logging.getLogger("Core")
    class_logger = logging.getLogger(klass.__name__)

    level = logging.INFO
    if args.verbose:
        level = logging.DEBUG

    for logger in [core_logger, class_logger]:
        coloredlogs.install(level=level, logger=logger)

    # Preflight checks
    for binary in ["ffmpeg", "nc"]:
        if which(binary) is None:
            logger.error(f"{binary} is not installed")
            sys.exit(1)

    args.fw_version = fw_state.newest(args.fw_version, args.fw_state_file, core_logger)

    if args.click_to_adopt is not None:
        try:
            args.token = await wait_for_token(args, core_logger)
        except (OSError, ValueError) as exc:
            core_logger.error("Could not start click-to-adopt: %s", exc)
            sys.exit(1)
    elif not args.token:
        args.token = await generate_token(args, logger)

    if not args.token:
        logger.error("A valid token is required")
        sys.exit(1)

    cam = klass(args, logger)
    c = Core(args, cam, core_logger)
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        await c.run()
    except asyncio.CancelledError:
        pass
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def main():
    asyncio.run(run())


if __name__ == "__main__":
    main()
