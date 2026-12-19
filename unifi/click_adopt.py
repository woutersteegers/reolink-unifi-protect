"""Discovery and controller-initiated adoption for camera and floodlight proxies."""

import asyncio
import ipaddress
import json
import os
import socket
import ssl
import stat
import struct
import tempfile
from pathlib import Path

from aiohttp import web

from unifi.device_certificate import create_if_missing

DISCOVERY_PORT = 10001
DISCOVERY_GROUP = "233.89.188.1"
DISCOVERY_PROBE = b"\x01\x00\x00\x00"
MANAGEMENT_PORT = 443
LIGHT_PORT = 8080


def read_token(path: Path) -> str | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd) as handle:
        mode = os.fstat(handle.fileno()).st_mode
        if not stat.S_ISREG(mode) or mode & 0o077:
            raise ValueError("The adoption token file must be a private regular file")
        token = handle.read(4097).strip()
    if not 0 < len(token) <= 4096:
        raise ValueError("Invalid saved adoption token")
    return token


def save_private_text(path: Path, value: str) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(value + "\n")
            handle.flush()
            os.fsync(handle.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def announcement(args, address: ipaddress.IPv4Address, *, light=False) -> bytes:
    mac = bytes.fromhex(args.mac.replace(":", ""))
    if len(mac) != 6 or mac[0] & 1 or not any(mac) or mac.hex() == "aabbccddeeff":
        raise ValueError("Click-to-adopt requires a stable unicast MAC")
    if light:
        # Protect resolves the light by SKU. A camera system ID takes precedence.
        identity = ((21, args.model.encode()), (63, b"\x01"))
    else:
        sysid = int(args.sysid, 0)
        if not 0 < sysid < 65536:
            raise ValueError(
                "Click-to-adopt requires a recognized 16-bit camera system ID"
            )
        identity = ((16, struct.pack("<H", sysid)),)

    fields = (
        (1, mac),
        (2, mac + address.packed),
        (47, mac + address.packed),
        (3, args.fw_version.encode()),
        (11, args.name.encode()),
        (12, args.platform.encode()),
        (15, struct.pack("!HH", 1, LIGHT_PORT if light else MANAGEMENT_PORT)),
        *identity,
        (20, args.model.encode()),
        (23, b"\x01"),
    )
    payload = b"".join(
        struct.pack("!BH", tag, len(value)) + value for tag, value in fields
    )
    return struct.pack("!BBH", 1, 0, len(payload)) + payload


class Discovery(asyncio.DatagramProtocol):
    def __init__(self, controller: str, response: bytes, sender: socket.socket):
        self.controller = controller
        self.response = response
        self.sender = sender

    def datagram_received(self, data, peer):
        if peer[0] == self.controller and data == DISCOVERY_PROBE:
            self.sender.sendto(self.response, peer)


async def wait_for_token(args, logger) -> str:
    path = args.click_to_adopt
    if token := read_token(path):
        return token
    if not path.parent.is_dir():
        raise ValueError("The adoption token directory must exist")
    if not args.sysid or not args.platform:
        raise ValueError(
            "Click-to-adopt requires --sysid and --platform for native discovery"
        )
    return await listen(args, logger, light=False)


async def listen(args, logger, *, light):
    address = ipaddress.IPv4Address(args.ip)
    local = str(address)
    loop = asyncio.get_running_loop()
    results = await loop.getaddrinfo(
        args.host, None, family=socket.AF_INET, type=socket.SOCK_STREAM
    )
    controller = results[0][4][0]
    response = announcement(args, address, light=light)
    token_ready = loop.create_future()
    accepted = False
    authorized = getattr(args, "recovery_authorized", None)
    ready = getattr(args, "recovery_ready", None)

    @web.middleware
    async def controller_only(request, handler):
        if request.remote != controller:
            raise web.HTTPForbidden()
        return await handler(request)

    async def login(request):
        # This one-shot API serves only synthetic device status. It has no
        # access to a camera account or any Protect administrator credentials.
        return web.json_response({})

    async def status(request):
        return web.json_response(
            {
                "fw": {"semver": args.fw_version},
                "board": {"hwaddr": args.mac, "name": args.model},
            }
        )

    async def manage(request):
        nonlocal accepted
        if authorized is not None and not authorized.is_set():
            raise web.HTTPForbidden()
        try:
            body = await request.json()
            if not light:
                body = body["mgmt"]
                if body["protocol"] != "wss":
                    raise ValueError
            token = body["token"]
            if not isinstance(token, str):
                raise ValueError
            if (
                not 0 < len(token) <= 4096
                or not token.isascii()
                or not token.isprintable()
            ):
                raise ValueError
            if any(character.isspace() for character in token):
                raise ValueError
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            raise web.HTTPBadRequest() from None
        if accepted:
            raise web.HTTPConflict()
        if not light:
            save_private_text(args.click_to_adopt, token)
        accepted = True
        reply = web.json_response({})
        try:
            await reply.prepare(request)
            await reply.write_eof()
        finally:
            if not token_ready.done():
                token_ready.set_result(token)
        return reply

    app = web.Application(client_max_size=8192, middlewares=[controller_only])
    if light:

        async def info(request):
            return web.json_response({"version": args.fw_version, "adopted": False})

        app.add_routes([web.post("/api/info", info), web.post("/api/adopt", manage)])
    else:
        app.add_routes(
            [
                web.post("/api/1.2/login", login),
                web.get("/api/1.2/status", status),
                web.post("/api/1.2/manage", manage),
            ]
        )
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    create_if_missing(Path(args.cert), address, common_name="Protect Camera Proxy")
    tls.load_cert_chain(args.cert)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    transport = None
    try:
        port = LIGHT_PORT if light else MANAGEMENT_PORT
        await web.TCPSite(runner, local, port, ssl_context=tls).start()
        with (
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener,
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender,
        ):
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("", DISCOVERY_PORT))
            listener.setsockopt(
                socket.IPPROTO_IP,
                socket.IP_ADD_MEMBERSHIP,
                socket.inet_aton(DISCOVERY_GROUP) + address.packed,
            )
            sender.bind((local, 0))
            transport, _ = await loop.create_datagram_endpoint(
                lambda: Discovery(controller, response, sender),
                sock=listener,
            )
            logger.info("Waiting for Protect at %s to adopt %s", controller, args.name)
            if ready is not None:
                ready.set()
            return await token_ready
    finally:
        if transport is not None:
            transport.close()
        await runner.cleanup()
