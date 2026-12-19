"""Optional hardware capability overrides for Protect's handshake."""

import argparse
import json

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
