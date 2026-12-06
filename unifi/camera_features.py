"""Optional hardware and detector capabilities for Protect’s handshake."""

import argparse
import asyncio
import json

import aiohttp

BOOLEAN_FLAGS = {
    "microphone": ("hasMic",),
    "speaker": ("speaker", "hasSpeaker"),
    "hdr": ("hdr", "hasHdr"),
    "wdr": ("hasWdr",),
    "horizontalFlip": ("horizontalFlip",),
    "verticalFlip": ("verticalFlip",),
    "accelerometer": ("accelerometer",),
    "hallwayMode": ("hallwayMode", "hasHallwayMode"),
    "infrared": ("truedaynight", "hasInfrared"),
    "privacyMask": ("privacyMask", "hasPrivacyMask"),
    "ptz": ("ptz", "isPtz"),
    "spotlight": ("flash", "hasFlash"),
    "doorbell": ("doorbell",),
}


def parse_camera_features(value: str) -> dict:
    try:
        config = json.loads(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("camera features must be valid JSON") from exc
    if not isinstance(config, dict):
        raise argparse.ArgumentTypeError("camera features must be a JSON object")
    flags = {}
    for feature, enabled in config.items():
        if feature == "shutterModes":
            if not isinstance(enabled, list) or any(
                not isinstance(mode, str) or not mode for mode in enabled
            ):
                raise argparse.ArgumentTypeError(
                    "shutterModes must be a list of strings"
                )
            flags["videoMode"] = enabled
        elif feature in BOOLEAN_FLAGS and type(enabled) is bool:
            flags.update(dict.fromkeys(BOOLEAN_FLAGS[feature], enabled))
            if feature == "microphone":
                flags["mic"] = int(enabled)
            if feature == "spotlight":
                flags["flashRange"] = 10 if enabled else 0
        else:
            raise argparse.ArgumentTypeError(
                f"unknown or invalid camera feature: {feature}"
            )
    return flags


def parse_detector_capabilities_port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a TCP port from 1 to 65535") from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("expected a TCP port from 1 to 65535")
    return port


async def fetch_detector_features(port: int, supported_types: set[str]) -> dict:
    url = f"http://127.0.0.1:{port}/capabilities"
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=1)
        ) as session:
            async with session.get(url, allow_redirects=False) as response:
                if response.status != 200:
                    return {}
                try:
                    await response.content.readexactly(4097)
                except asyncio.IncompleteReadError as end:
                    data = json.loads(end.partial)
                else:
                    return {}
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return {}

    if not isinstance(data, dict):
        return {}
    motion = data.get("motion")
    objects = data.get("objectTypes")
    audio = data.get("audioTypes", [])
    if (
        type(motion) is not bool
        or not isinstance(objects, list)
        or any(
            not isinstance(kind, str) or kind not in supported_types for kind in objects
        )
        or not isinstance(audio, list)
        or any(not isinstance(kind, str) for kind in audio)
    ):
        return {}

    object_types = list(dict.fromkeys(objects))
    return {
        "motionDetect": ["enhanced"] if motion else [],
        "hasMotionZones": motion,
        "smartDetect": object_types,
        "smartDetectTypes": object_types,
        "hasSmartDetect": bool(object_types),
        "smartDetectAudioTypes": [],
    }
