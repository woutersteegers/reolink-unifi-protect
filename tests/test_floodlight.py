"""Exercise discovery, adoption and light control against a local TLS controller."""

import asyncio
import socket
import ssl
import stat
import struct
import subprocess
from ipaddress import IPv4Address
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest
import websockets
from cryptography import x509

from unifi import click_adopt, device_certificate, floodlight


async def adopt_light(mac, cert):

    loop = asyncio.get_running_loop()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.setblocking(False)
        while True:
            await loop.sock_sendto(
                probe,
                click_adopt.DISCOVERY_PROBE,
                ("127.0.0.1", click_adopt.DISCOVERY_PORT),
            )
            try:
                data = await asyncio.wait_for(loop.sock_recv(probe, 2048), 0.1)
                break
            except TimeoutError:
                continue
    fields = {}
    offset = 4
    while offset < len(data):
        tag, size = struct.unpack_from("!BH", data, offset)
        offset += 3
        fields[tag] = data[offset : offset + size]
        offset += size
    assert fields[3] == b"1.13.6"
    assert fields[47] == bytes.fromhex(mac) + socket.inet_aton("127.0.0.1")
    assert fields[12] == fields[21] == b"UFP-SFL"
    assert fields[63] == fields[23] == bytes([1])
    assert 16 not in fields
    assert fields[15] == struct.pack("!HH", 1, click_adopt.LIGHT_PORT)
    url = f"https://127.0.0.1:{click_adopt.LIGHT_PORT}/api"
    connector = aiohttp.TCPConnector(ssl=ssl.create_default_context(cafile=str(cert)))
    async with aiohttp.ClientSession(connector=connector) as session:
        async with session.post(url + "/info") as reply:
            assert (await reply.json())["adopted"] is False
        payload = {"token": "light-only", "hosts": ["127.0.0.1:7442"]}
        async with session.post(url + "/adopt", json={"mgmt": payload}) as reply:
            assert reply.status == 400
        async with session.post(url + "/adopt", json=payload) as reply:
            assert reply.status == 200


async def test_floodlight(
    tmp_path, monkeypatch, unused_tcp_port_factory, unused_udp_port
):
    def identity(name):
        path = tmp_path / (name + ".pem")
        key = tmp_path / (name + ".key")
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=" + name,
                "-addext",
                (
                    "subjectAltName=DNS:localhost"
                    if name == "controller"
                    else "subjectAltName=IP:127.0.0.1"
                ),
                "-keyout",
                str(key),
                "-out",
                str(path),
            ],
            check=True,
            capture_output=True,
        )
        path.write_bytes(path.read_bytes() + key.read_bytes())
        return path

    server, camera_cert = map(identity, ("controller", "camera"))
    cert = tmp_path / "light.pem"

    args = SimpleNamespace(
        host="127.0.0.1",
        ip="127.0.0.1",
        mac="020000000011",
        name="Garage",
        cert=camera_cert,
    )

    def create(pin=server, click=True):
        return floodlight.Floodlight(
            args,
            cert=cert,
            state_dir=tmp_path,
            controller_cert=pin,
            click_to_adopt=click,
        )

    with pytest.raises(ValueError, match="own certificate"):
        floodlight.Floodlight(args, cert=camera_cert, state_dir=tmp_path)
    light = create()
    generated_pem = cert.read_bytes()
    device_cert = x509.load_pem_x509_certificates(generated_pem)[0]
    assert device_cert.not_valid_before_utc == device_certificate.NOT_BEFORE
    assert device_cert.not_valid_after_utc == device_certificate.NOT_AFTER
    san = device_cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    assert san.value.get_values_for_type(x509.IPAddress) == [IPv4Address(args.ip)]
    assert stat.S_IMODE(cert.stat().st_mode) == 0o600
    assert create().mac == light.mac
    assert cert.read_bytes() == generated_pem

    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(server)
    tls.load_verify_locations(cafile=str(cert))
    tls.verify_mode = ssl.CERT_REQUIRED
    writes = []

    async def set_light(on, duration):
        writes.append((on, duration))
        light.report(on)
        return True

    sessions = asyncio.Queue()

    async def controller(ws):
        await sessions.put(ws)
        await ws.wait_closed()

    async def receive(stream, count):
        return [await anext(stream) for _ in range(count)]

    async with websockets.serve(
        controller, "127.0.0.1", 0, ssl=tls, subprotocols=None
    ) as listener:
        monkeypatch.setattr(floodlight, "PORT", listener.sockets[0].getsockname()[1])

        wrong = create(camera_cert, False)
        assert wrong.tls.verify_mode == ssl.CERT_REQUIRED
        with pytest.raises(ssl.SSLCertVerificationError):
            await wrong.connect(None)
        # Even a valid chain must fail if the leaf differs from the pin.
        wrong.tls.load_verify_locations(cafile=str(server))
        with pytest.raises(ssl.SSLCertVerificationError, match="Unexpected Protect"):
            await wrong.connect(None)
        assert sessions.empty()

        monkeypatch.setattr(click_adopt, "LIGHT_PORT", unused_tcp_port_factory())
        monkeypatch.setattr(click_adopt, "DISCOVERY_PORT", unused_udp_port)
        # Interrupt enrollment before the controller accepts the certificate.
        with monkeypatch.context() as interrupted:
            interrupted.setattr(click_adopt, "listen", AsyncMock(return_value="unused"))
            interrupted.setattr(
                websockets, "connect", Mock(side_effect=ConnectionError)
            )
            with pytest.raises(ConnectionError):
                await create().connect(None)
        assert not list(tmp_path.glob("*.adopted"))

        async with asyncio.timeout(15):
            light.report(False)
            task = asyncio.create_task(light.run(set_light))
            try:
                await adopt_light(light.mac, cert)
                ws = await sessions.get()
                assert ws.request_headers["Sec-WebSocket-Protocol"] == "ucp4"
                assert ws.subprotocol is None
                assert ws.request_headers["x-ident"] == light.mac
                assert ws.request_headers["x-fingerprint"] == light.fingerprint
                assert ws.request_headers["x-token"] == "light-only"
                assert ws.request_headers["x-version"] == "1.13.6"
                assert ws.request_headers["x-type"] == "UFP-SFL"
                assert ws.request_headers["x-adopted"] == "false"

                stream = floodlight.messages(ws)
                header, body = await anext(stream)
                assert header["name"] == "lightEvent" and body == {"state": "off"}

                def request(key, action, body):
                    return floodlight.packet(
                        {"id": key, "type": "request", "action": action}, body
                    )

                info = request("info", "getInfo", {})
                await ws.send(info[:5])
                await ws.send(
                    info[5:] + request("mode", "changeLightSettings", {"mode": "off"})
                )
                replies = await receive(stream, 2)
                assert [h["id"] for h, _ in replies] == ["info", "mode"]
                assert replies[0][1]["version"] == "1.13.6"

                for on in (True, False):
                    await ws.send(
                        request(
                            "switch",
                            "changeLightSettings",
                            {"isLedForceOn": on, "ledDuration": 200 if on else 0},
                        )
                    )
                    replies = await receive(stream, 2)
                    assert any(
                        h["type"] == "response"
                        and h["id"] == "switch"
                        and h["errorCode"] == 0
                        for h, _ in replies
                    )
                    assert any(
                        h.get("name") == "lightEvent"
                        and b["state"] == ("on" if on else "off")
                        for h, b in replies
                    )
                await ws.send(
                    request("bad", "changeLightSettings", {"isLedForceOn": "false"})
                )
                assert (await anext(stream))[0]["errorCode"] != 0

                async def update(version):
                    uri = f"https://nvr/internal/update?version={version}"
                    await ws.send(request("fw", "updateFirmware", {"uri": uri}))
                    header, _ = await anext(stream)
                    assert header["id"] == "fw"
                    return header["errorCode"]

                for invalid in ("", "1.13.5", "1.14.0&version=2.0.0", "bad"):
                    assert await update(invalid) != 0
                assert await update("1.13.6") == 0
                with monkeypatch.context() as failed:
                    failed.setattr(
                        click_adopt, "save_private_text", Mock(side_effect=OSError)
                    )
                    assert await update("1.13.10") != 0
                assert not light.version_file.exists()
                assert await update("1.13.10") == 0
                assert light.version_file.read_text().strip() == "1.13.10"
                again = await sessions.get()
                assert again.request_headers["x-version"] == ("1.13.10")
                assert again.request_headers["x-ident"] == light.mac
                assert again.request_headers["x-adopted"] == "true"
                assert "x-token" not in again.request_headers
                assert (await anext(floodlight.messages(again)))[1] == {"state": "off"}

            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            assert writes == [(True, 200), (False, 0)]
            assert light.marker.read_bytes() == b""
            assert light.marker.stat().st_mode & 0o777 == 0o600
            light = create()
            assert light.discovery is None
            light.report(False)
            task = asyncio.create_task(light.run(set_light))
            try:
                restarted = await sessions.get()
                assert restarted.request_headers["x-version"] == "1.13.10"
                assert restarted.request_headers["x-fingerprint"] == light.fingerprint
                assert restarted.request_headers["x-adopted"] == "true"
                assert "x-token" not in restarted.request_headers
                stream = floodlight.messages(restarted)
                assert (await anext(stream))[1] == {"state": "off"}
                await restarted.send(info)
                assert (await anext(stream))[1]["version"] == "1.13.10"

            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
