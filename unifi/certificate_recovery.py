"""Interactive in-place recovery of an adopted Protect camera."""

import asyncio
import re
import shlex
import sys
from copy import copy
from getpass import getpass
from ipaddress import IPv4Address
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, CookieJar

from unifi.certificate_reissue import reissue
from unifi.click_adopt import announcement, listen


def mac_of(camera):
    return (camera.get("mac") or "").replace(":", "").upper()


def matching_camera(bootstrap, mac):
    matches = [camera for camera in bootstrap["cameras"] if mac_of(camera) == mac]
    if len(matches) != 1 or not matches[0].get("isAdopted"):
        raise ValueError(f"Protect must show exactly one adopted camera for MAC {mac}")
    camera = matches[0]
    if not re.fullmatch(r"[0-9a-f]{24}", camera.get("id") or ""):
        raise ValueError("Protect returned an invalid camera record ID")
    return camera


def camera_settings(camera):
    fields = {
        "name",
        "videoCodec",
        "videoMode",
        "pairedCamera",
        "pairedCameraId",
        "aiPortId",
    }
    return {
        key: value
        for key, value in camera.items()
        if key.endswith("Settings") or key in fields
    }


def camera_pairings(bootstrap, camera_id):
    pairs = []
    for collection in ("lights", "sensors", "chimes"):
        for accessory in bootstrap.get(collection, []):
            single = accessory.get("camera") or accessory.get("cameraId")
            if isinstance(single, dict):
                single = single.get("id")
            multiple = accessory.get("cameraIds") or ()
            if single == camera_id or camera_id in multiple:
                pairs.append((collection, accessory["id"]))
    return sorted(pairs)


class ProtectRecovery:
    def __init__(self, session, origin):
        self.session = session
        self.origin = origin
        self.csrf = None

    async def request(self, path, *, payload=None):
        headers = {"X-CSRF-Token": self.csrf} if self.csrf else {}
        method = "GET" if payload is None else "POST"
        try:
            async with self.session.request(
                method,
                self.origin + path,
                headers=headers,
                json=payload,
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise ValueError(
                        f"Protect returned HTTP {response.status} for {path}"
                    )
                self.csrf = response.headers.get("X-CSRF-Token") or self.csrf
                data = await response.json(content_type=None)
                if not isinstance(data, dict):
                    raise ValueError(f"Protect did not return an object for {path}")
                return data
        except ClientError as exc:
            raise ValueError(f"Protect HTTPS request failed for {path}: {exc}") from exc

    async def login(self, username, password):
        await self.request(
            "/api/auth/login",
            payload={
                "username": username,
                "password": password,
                "rememberMe": False,
            },
        )

    async def bootstrap(self):
        return await self.request("/proxy/protect/api/bootstrap")

    async def camera(self, camera_id):
        return await self.request(f"/proxy/protect/api/cameras/{camera_id}")

    async def readopt(self, camera_id):
        return await self.request(
            f"/proxy/protect/api/cameras/{camera_id}/readopt?reset=false", payload={}
        )


def verify_identity(camera, original):
    if (
        camera.get("id") != original["id"]
        or mac_of(camera) != mac_of(original)
        or not camera.get("isAdopted")
    ):
        raise ValueError("Protect returned a different or unadopted camera record")


async def wait_for_camera(protect, original, *, recovering):
    async with asyncio.timeout(120):
        while True:
            camera = await protect.camera(original["id"])
            verify_identity(camera, original)
            connected = camera.get("state") == "CONNECTED"
            eligible = not connected and camera.get("canAdopt")
            ready = eligible if recovering else connected
            if ready:
                return camera
            await asyncio.sleep(2)


async def request_recovery(args, logger, protect, original, baseline_settings):
    ready, authorized = asyncio.Event(), asyncio.Event()
    recovery = copy(args)
    recovery.recovery_ready = ready
    recovery.recovery_authorized = authorized
    listener = asyncio.create_task(listen(recovery, logger, light=False))

    async def confirm_and_request():
        await ready.wait()
        logger.info(
            "Waiting for Protect to mark the existing record eligible for recovery"
        )
        try:
            await wait_for_camera(protect, original, recovering=True)
        except TimeoutError:
            raise ValueError(
                "The camera did not become eligible for no-reset recovery"
            ) from None
        reply = await asyncio.to_thread(
            input,
            f"Send readopt with reset=false for {original['id']} [type yes to confirm]? ",
        )
        if reply.strip().lower() != "yes":
            return False
        camera = await protect.camera(original["id"])
        verify_identity(camera, original)
        if camera.get("state") == "CONNECTED" or not camera.get("canAdopt"):
            raise ValueError("The camera is no longer eligible for recovery")
        if camera_settings(camera) != baseline_settings:
            raise ValueError("The camera settings changed before recovery")
        authorized.set()
        try:
            async with asyncio.timeout(180):
                result = await protect.readopt(original["id"])
                verify_identity(result, original)
                await asyncio.shield(listener)
        except TimeoutError:
            raise ValueError(
                "Timed out after sending readopt; keep both credential sets and check Protect"
            ) from None
        except (ValueError, OSError, asyncio.CancelledError):
            logger.warning(
                "The recovery request may have reached Protect. Keep both credential sets."
            )
            raise
        return True

    operator = asyncio.create_task(confirm_and_request())
    try:
        done, _ = await asyncio.wait(
            (listener, operator), return_when=asyncio.FIRST_COMPLETED
        )
        if listener in done:
            listener.result()
        return await operator
    finally:
        listener.cancel()
        operator.cancel()
        await asyncio.gather(listener, operator, return_exceptions=True)


async def recover_certificate(args, logger):
    if not sys.stdin.isatty():
        raise ValueError("Run interactive certificate recovery from a terminal")
    address = IPv4Address(args.ip)
    if not args.sysid or not args.platform:
        raise ValueError("Recovery requires the camera's native --sysid and --platform")
    announcement(args, address)
    origin = urlsplit(f"https://{args.host}")
    if (
        not origin.hostname
        or origin.port is not None
        or origin.username
        or origin.password
        or origin.path
        or origin.query
        or origin.fragment
    ):
        raise ValueError("--host must be the Protect console hostname or IPv4 address")
    username = input("Local Protect username: ").strip()
    password = getpass("Local Protect password: ")
    if not username or not password:
        raise ValueError("Enter a Protect username and password")
    # Accept a console's session cookie on an IP address and still verify HTTPS.
    async with ClientSession(
        cookie_jar=CookieJar(unsafe=True), timeout=ClientTimeout(total=20)
    ) as session:
        protect = ProtectRecovery(session, origin.geturl())
        await protect.login(username, password)
        del password
        bootstrap = await protect.bootstrap()
        original = matching_camera(bootstrap, args.mac.replace(":", "").upper())
        if original.get("state") != "CONNECTED":
            raise ValueError("Start with the existing proxy connected to Protect")
        camera = await protect.camera(original["id"])
        verify_identity(camera, original)
        before = camera_settings(camera)
        pairs = camera_pairings(bootstrap, original["id"])
        logger.info(
            "Matched %s (record %s, MAC %s)",
            camera.get("name"),
            original["id"],
            mac_of(original),
        )
        destination = args.recover_certificate
        destination.mkdir(mode=0o700)
        pem, token = destination / "client.pem", destination / "token"
        reissue(Path(args.cert), pem, address)
        args.click_to_adopt = token
        logger.info("Staged the replacement PEM in %s", destination)
        input("Stop the existing proxy manually, then press Enter: ")
        if not await request_recovery(args, logger, protect, original, before):
            logger.info(
                "Recovery cancelled before sending the request. "
                "Restart with the original credentials."
            )
            return
        options = shlex.join(["--cert", str(pem), "--click-to-adopt", str(token)])
        logger.info(
            "Start the proxy manually with the same camera options and %s", options
        )
        input("After starting the proxy, press Enter to verify it in Protect: ")
        try:
            current = await wait_for_camera(protect, original, recovering=False)
        except TimeoutError:
            raise ValueError(
                "The original camera record did not reconnect; keep both credential sets"
            ) from None
        after = camera_settings(current)
        if before != after:
            changed = sorted(
                key
                for key in before.keys() | after.keys()
                if before.get(key) != after.get(key)
            )
            raise ValueError(f"Camera settings changed: {', '.join(changed)}")
        updated = await protect.bootstrap()
        verify_identity(matching_camera(updated, mac_of(original)), original)
        if camera_pairings(updated, original["id"]) != pairs:
            raise ValueError("The camera's Protect pairing relationships changed")
        logger.info("Verified the original Protect record, camera settings and pairing")
