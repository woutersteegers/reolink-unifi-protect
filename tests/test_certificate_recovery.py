import asyncio
import ssl
import stat
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from aiohttp import ClientSession, web
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from unifi import certificate_recovery, certificate_reissue, click_adopt


@pytest.fixture
def adoption_site(monkeypatch):
    ready = asyncio.Event()
    bound = None
    site_class = web.TCPSite

    class TestSite(site_class):
        def __init__(self, runner, host, port, **kwargs):
            super().__init__(runner, host, 0, **kwargs)

        async def start(self):
            nonlocal bound
            await super().start()
            bound = self._server.sockets[0].getsockname()[1]
            ready.set()

    monkeypatch.setattr(click_adopt.web, "TCPSite", TestSite)
    monkeypatch.setattr(click_adopt, "DISCOVERY_PORT", 0)

    async def port():
        await asyncio.wait_for(ready.wait(), 2)
        return bound

    return port


def adoption_args(tmp_path):
    return SimpleNamespace(
        click_to_adopt=tmp_path / "token",
        host="127.0.0.1",
        ip="127.0.0.1",
        mac="021122334455",
        sysid="0xa598",
        platform="fixture",
        model="fixture",
        fw_version="1.0.0",
        name="Test camera",
        cert=tmp_path / "client.pem",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [None, "settings", "pairing"])
async def test_interactive_recovery_keeps_existing_identity(
    tmp_path, adoption_site, monkeypatch, change
):
    args = adoption_args(tmp_path)
    args.recover_certificate = tmp_path / "recovery"
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, args.ip)])
    now = datetime.now(UTC)
    legacy = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    certificate_reissue.write_identity(args.cert, key, legacy)
    old = args.cert.read_bytes()
    saved_token = args.click_to_adopt
    click_adopt.save_private_text(saved_token, "original-token")
    camera_id = "a" * 24
    connected = {
        "id": camera_id,
        "mac": args.mac,
        "name": args.name,
        "isAdopted": True,
        "state": "CONNECTED",
        "recordingSettings": {"mode": "always"},
    }
    disconnected = dict(connected, state="DISCONNECTED", canAdopt=True)
    inventory = {
        "cameras": [connected],
        "lights": [{"id": "fixture", "camera": camera_id}],
    }
    after = dict(inventory, lights=[] if change == "pairing" else inventory["lights"])
    returned = (
        dict(connected, recordingSettings={"mode": "never"})
        if change == "settings"
        else connected
    )
    protect = AsyncMock()
    protect.bootstrap.side_effect = [inventory, after]
    protect.camera.side_effect = [connected, disconnected, disconnected, returned]

    async def controller_readopt(requested_id):
        assert requested_id == camera_id
        port = await adoption_site()
        tls = ssl.create_default_context(cafile=args.cert)
        # The older client certificate has a CN and no SAN.
        tls.check_hostname = False
        async with ClientSession() as session:
            async with session.post(
                f"https://127.0.0.1:{port}/api/1.2/manage",
                json={"mgmt": {"protocol": "wss", "token": "recovery-token"}},
                ssl=tls,
            ) as response:
                assert response.status == 200
        return disconnected

    protect.readopt.side_effect = controller_readopt
    monkeypatch.setattr(
        certificate_recovery, "ProtectRecovery", Mock(return_value=protect)
    )
    monkeypatch.setattr(certificate_recovery.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(certificate_recovery, "getpass", lambda _: "fixture-password")
    responses = iter(("operator", "", "yes", ""))
    monkeypatch.setattr("builtins.input", lambda _: next(responses))
    operation = asyncio.wait_for(
        certificate_recovery.recover_certificate(args, Mock()), 3
    )
    if change:
        with pytest.raises(ValueError, match=change):
            await operation
    else:
        await operation
    protect.readopt.assert_awaited_once_with(camera_id)
    target = args.recover_certificate
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    assert click_adopt.read_token(target / "token") == "recovery-token"
    replacement = x509.load_pem_x509_certificates((target / "client.pem").read_bytes())[
        0
    ]
    previous = x509.load_pem_x509_certificates(old)[0]
    assert previous.public_key() == replacement.public_key()
    assert previous.serial_number != replacement.serial_number
    assert previous.subject == replacement.subject
    assert replacement.not_valid_after_utc == certificate_reissue.NOT_AFTER
    assert args.cert.read_bytes() == old
    assert click_adopt.read_token(saved_token) == "original-token"


@pytest.mark.asyncio
async def test_declining_recovery_does_not_send_readopt(tmp_path, monkeypatch):
    args = adoption_args(tmp_path)
    camera = {
        "id": "b" * 24,
        "mac": args.mac,
        "isAdopted": True,
        "state": "DISCONNECTED",
        "canAdopt": True,
    }
    protect = AsyncMock()
    protect.camera.return_value = camera

    async def listener(args, logger, *, light):
        assert light is False
        args.recovery_ready.set()
        try:
            await asyncio.Future()
        finally:
            assert not args.recovery_authorized.is_set()

    monkeypatch.setattr(certificate_recovery, "listen", listener)
    monkeypatch.setattr("builtins.input", lambda _: "no")
    result = await certificate_recovery.request_recovery(
        args, Mock(), protect, camera, {}
    )
    assert result is False
    protect.readopt.assert_not_awaited()


@pytest.mark.asyncio
async def test_recovery_request_uses_explicit_no_reset_and_csrf():
    session = MagicMock()
    response = session.request.return_value.__aenter__.return_value
    response.status = 200
    response.headers = {"X-CSRF-Token": "fixture"}
    response.json = AsyncMock(return_value={})
    protect = certificate_recovery.ProtectRecovery(session, "https://protect.example")
    await protect.login("operator", "fixture-password")
    await protect.readopt("c" * 24)
    session.request.assert_called_with(
        "POST",
        f"https://protect.example/proxy/protect/api/cameras/{'c' * 24}/readopt?reset=false",
        headers={"X-CSRF-Token": "fixture"},
        json={},
        allow_redirects=False,
    )
