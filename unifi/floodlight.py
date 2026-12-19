"""A separate Protect UCP4 floodlight driven by a camera input."""

import asyncio
import hashlib
import json
import logging
import re
import ssl
import struct
import time
import uuid
import zlib
from ipaddress import IPv4Address
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import websockets

from unifi import click_adopt
from unifi.device_certificate import create_if_missing

LOG = logging.getLogger("Core.floodlight")
MODEL = "UFP-SFL"
FIRMWARE = "1.13.6"
PORT = 7442
PART = struct.Struct("!BBBBI")
LIMIT = 256 * 1024


def version_key(version):
    if not re.fullmatch(
        r"(?:0|[1-9][0-9]{0,5})(?:[.](?:0|[1-9][0-9]{0,5})){2}", version
    ):
        raise ValueError("Invalid light firmware version")
    return tuple(map(int, version.split(".")))


def packet(header, body):
    def part(kind, value):
        data = json.dumps(value, separators=(",", ":")).encode()
        return PART.pack(kind, 1, 0, 0, len(data)) + data

    return part(
        1, {"timestamp": int(time.time() * 1000), "id": str(uuid.uuid4()), **header}
    ) + part(2, body)


async def messages(ws):
    """A request consists of two length-prefixed parts, independent of WS boundaries."""
    buffer = bytearray()
    header = None
    async for data in ws:
        if not isinstance(data, bytes):
            raise ValueError("Expected binary UCP4 data")
        buffer.extend(data)
        while len(buffer) >= PART.size:
            kind, fmt, compressed, _, size = PART.unpack_from(buffer)
            if kind != (1 if header is None else 2) or size > LIMIT or compressed > 1:
                raise ValueError("Invalid UCP4 frame")
            end = PART.size + size
            if len(buffer) < end:
                break
            raw = buffer[PART.size : end]
            del buffer[:end]
            if compressed:
                decoder = zlib.decompressobj()
                raw = decoder.decompress(raw, LIMIT + 1)
                if len(raw) > LIMIT or not decoder.eof or decoder.unused_data:
                    raise ValueError("Invalid compressed UCP4 frame")
            obj = json.loads(raw) if fmt == 1 else None
            if kind == 1:
                if not isinstance(obj, dict):
                    raise ValueError("Missing UCP4 header")
                header = obj
            else:
                yield header, obj
                header = None


def certificate(path):
    pem = Path(path).read_text()
    start = pem.index("-----BEGIN CERTIFICATE-----")
    end = pem.index("-----END CERTIFICATE-----", start) + len(
        "-----END CERTIFICATE-----"
    )
    return ssl.PEM_cert_to_DER_cert(pem[start:end])


def fingerprint(path):
    return hashlib.sha256(certificate(path)).hexdigest()


def pinned_context(path):
    # CloudKey's device certificate can have only a CN and no DNS SAN.
    expected = certificate(path)

    class PinnedTLS(ssl.SSLObject):
        def do_handshake(self):
            super().do_handshake()
            if self.getpeercert(binary_form=True) != expected:
                raise ssl.SSLCertVerificationError(
                    "Unexpected Protect device certificate"
                )

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=expected)
    context.check_hostname = False
    context.sslobject_class = PinnedTLS
    return context


class Floodlight:
    def __init__(
        self, args, *, cert, state_dir, controller_cert=None, click_to_adopt=False
    ):
        self.host = args.host
        cert = Path(cert)
        if cert.resolve() == Path(args.cert).resolve():
            raise ValueError("The floodlight requires its own certificate and MAC")
        if click_to_adopt:
            create_if_missing(
                cert, IPv4Address(args.ip), common_name="Protect Floodlight Proxy"
            )
        self.fingerprint = fingerprint(cert)
        self.mac = "02" + self.fingerprint[:10].upper()
        camera_mac = args.mac.replace(":", "").upper()
        if self.mac == camera_mac or self.fingerprint == fingerprint(args.cert):
            raise ValueError("The floodlight requires its own certificate and MAC")
        self.version_file = state_dir / f"floodlight-{self.mac}.version"
        self.version = FIRMWARE
        try:
            saved = self.version_file.read_text().strip()
            self.version = max(FIRMWARE, saved, key=version_key)
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            LOG.warning("Cannot read saved light version, using %s", FIRMWARE)
        self.server_name = self.host
        if controller_cert:
            self.tls = pinned_context(controller_cert)
            self.server_name = "localhost"
        else:
            self.tls = ssl.create_default_context()
        self.tls.load_cert_chain(cert)
        self.source = (
            (args.ip, 0)
            if getattr(args, "bind_source", False) or click_to_adopt
            else None
        )
        self.discovery = None
        self.adoption_token = None
        if click_to_adopt:
            self.marker = state_dir / f"floodlight-{self.mac}.adopted"
            if not self.marker.exists():
                self.discovery = SimpleNamespace(
                    host=self.host,
                    ip=args.ip,
                    mac=self.mac,
                    cert=cert,
                    model=MODEL,
                    platform=MODEL,
                    name=f"{args.name} Floodlight",
                    fw_version=self.version,
                )
        self.changed = asyncio.Event()
        self.state = None

    def report(self, on: bool):
        """Publish confirmed state, including changes made outside Protect."""
        self.state = "on" if on else "off"
        self.changed.set()

    async def events(self, ws):
        while True:
            await self.changed.wait()
            self.changed.clear()
            await ws.send(
                packet({"type": "event", "name": "lightEvent"}, {"state": self.state})
            )

    async def apply(self, set_light, body):
        if not isinstance(body, dict):
            return False
        if "isLedForceOn" not in body:
            # Protect pushes mode and PIR configuration on every connection.
            return "mode" in body
        on, duration = body["isLedForceOn"], body.get("ledDuration", 0)
        if (
            type(on) is not bool
            or type(duration) is not int
            or not 0 <= duration < 2**31
        ):
            return False
        return await set_light(on, duration)

    def update_firmware(self, body):
        # Protect includes the target in the query. Never fetch the image.
        uri = body.get("uri") if isinstance(body, dict) else None
        if not isinstance(uri, str):
            raise ValueError
        query = parse_qs(urlsplit(uri).query, keep_blank_values=True, max_num_fields=32)
        (version,) = query.get("version", [])
        if version == self.version:
            return False
        if version_key(version) < version_key(self.version):
            raise ValueError
        click_adopt.save_private_text(self.version_file, version)
        self.version = version
        return True

    async def serve(self, ws, set_light):
        if self.state is not None:
            self.changed.set()
        sender = asyncio.create_task(self.events(ws))
        try:
            async for header, body in messages(ws):
                if header.get("type") != "request":
                    continue
                action = header.get("action")
                reply = {}
                error = ""
                reconnect = False
                if action == "updateFirmware":
                    try:
                        reconnect = self.update_firmware(body)
                    except ValueError:
                        error = "Invalid or older light firmware version"
                    except OSError:
                        error = "Cannot save light firmware version"
                elif action == "getInfo":
                    reply = {
                        "version": self.version,
                        "uptime": int(time.monotonic() - self.started),
                        "featureFlags": {},
                    }
                elif action == "changeLightSettings":
                    if not await self.apply(set_light, body):
                        error = "Light settings rejected or not acknowledged"
                elif action not in ("networkStatus", "setInfo"):
                    error = "Unsupported light action"
                await ws.send(
                    packet(
                        {
                            "id": header["id"],
                            "type": "response",
                            "errorCode": int(bool(error)),
                            "error": error,
                        },
                        reply,
                    )
                )
                if reconnect:
                    LOG.info(
                        "Reconnecting virtual floodlight with version %s", self.version
                    )
                    return
        finally:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)

    async def connect(self, set_light):
        if self.discovery and not self.adoption_token:
            self.adoption_token = await click_adopt.listen(
                self.discovery, LOG, light=True
            )
        token = self.adoption_token
        headers = {
            "x-ident": self.mac,
            "x-mode": "0",
            "x-type": MODEL,
            "x-version": self.version,
            "x-fingerprint": self.fingerprint,
            "x-adopted": "false" if token else "true",
            "x-guid": str(uuid.uuid4()),
        }
        if token:
            headers["x-token"] = token
        if self.source:
            headers["x-ip"] = self.source[0]
        async with websockets.connect(
            f"wss://{self.host}:{PORT}/",
            ssl=self.tls,
            server_hostname=self.server_name,
            local_addr=self.source,
            subprotocols=["ucp4"],
            extra_headers=headers,
            max_size=LIMIT,
            close_timeout=2,
        ) as ws:
            # Protect 7.4.118 accepts UCP4 without echoing the subprotocol.
            if ws.subprotocol not in (None, "ucp4"):
                raise ValueError("Protect did not negotiate UCP4")
            if self.discovery:
                # Protect pins this certificate during the first successful handshake.
                self.adoption_token = None
                self.marker.touch(mode=0o600)
                self.discovery = None
            LOG.info("Connected virtual floodlight %s", self.mac)
            await self.serve(ws, set_light)

    async def run(self, set_light):
        """Run until cancelled. Await set_light(on, duration_ms) for each command."""
        self.started = time.monotonic()
        while True:
            try:
                await self.connect(set_light)
            except websockets.InvalidStatusCode as exc:
                if (
                    self.discovery
                    and self.adoption_token
                    and exc.status_code in (401, 403)
                ):
                    self.adoption_token = None
                    LOG.warning(
                        "Floodlight adoption rejected. Waiting for a new Adopt request"
                    )
                    continue
                LOG.error("Floodlight connection rejected (HTTP %s)", exc.status_code)
                return
            except ssl.SSLCertVerificationError:
                LOG.error("Cannot verify the Protect device server certificate")
                return
            except (OSError, websockets.ConnectionClosed) as exc:
                LOG.warning("Floodlight disconnected (%s)", type(exc).__name__)
            except Exception as exc:
                # Never log request headers or the adoption token.
                LOG.error("Floodlight stopped (%s)", type(exc).__name__)
                return
            await asyncio.sleep(5)
