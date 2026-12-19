import asyncio
import ssl
import stat
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from aiohttp import ClientSession, web
from cryptography import x509

from unifi import click_adopt, device_certificate


@pytest.mark.asyncio
async def test_saved_token_skips_discovery(tmp_path):
    path = tmp_path / "token"
    click_adopt.save_private_text(path, "existing-token")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert (
        await click_adopt.wait_for_token(SimpleNamespace(click_to_adopt=path), Mock())
        == "existing-token"
    )
    path.chmod(0o644)
    with pytest.raises(ValueError, match="private regular file"):
        click_adopt.read_token(path)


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
async def test_malformed_adoption_keeps_waiting_for_valid_token(
    tmp_path, adoption_site
):
    args = adoption_args(tmp_path)
    task = asyncio.create_task(click_adopt.wait_for_token(args, Mock()))
    try:
        port = await adoption_site()
        certificate = x509.load_pem_x509_certificates(args.cert.read_bytes())[0]
        assert certificate.not_valid_before_utc == device_certificate.NOT_BEFORE
        assert certificate.not_valid_after_utc == device_certificate.NOT_AFTER
        assert (
            str(
                certificate.extensions.get_extension_for_class(
                    x509.SubjectAlternativeName
                ).value.get_values_for_type(x509.IPAddress)[0]
            )
            == args.ip
        )
        assert stat.S_IMODE(args.cert.stat().st_mode) == 0o600
        tls = ssl.create_default_context(cafile=args.cert)
        async with ClientSession() as session:
            url = f"https://127.0.0.1:{port}/api/1.2/manage"
            for data in (
                {},
                {"mgmt": {"protocol": "http", "token": "token"}},
                {"mgmt": {"protocol": "wss", "token": "two words"}},
            ):
                async with session.post(url, json=data, ssl=tls) as response:
                    assert response.status == 400
                assert not args.click_to_adopt.exists()
            async with session.post(
                url, json={"mgmt": {"protocol": "wss", "token": "fresh-token"}}, ssl=tls
            ) as response:
                assert response.status == 200
        assert await asyncio.wait_for(task, 2) == "fresh-token"
        assert click_adopt.read_token(args.click_to_adopt) == "fresh-token"
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", port)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelled_adoption_releases_listener(tmp_path, adoption_site):
    task = asyncio.create_task(
        click_adopt.wait_for_token(adoption_args(tmp_path), Mock())
    )
    try:
        port = await adoption_site()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", port)
