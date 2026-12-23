"""The WebSocket handshake carries the GUID Protect uses to look up the device icon."""

import argparse
import ipaddress
import logging

from unifi.core import Core
from unifi.device_certificate import create_if_missing


def _headers(tmp_path, **extra):
    cert = tmp_path / "client.pem"
    create_if_missing(cert, ipaddress.IPv4Address("192.0.2.2"), common_name="test")
    args = argparse.Namespace(
        host="192.0.2.1",
        token="t",
        mac="74:AC:B9:52:84:64",
        cert=str(cert),
        sysid="0xa061",
        ip="192.0.2.2",
        fw_version="5.6.27",
        **extra,
    )
    return Core(args, camera=None, logger=logging.getLogger("test"))._headers()


def test_guid_flag_is_sent_as_x_guid(tmp_path):
    guid = "faeb2edd-6165-453c-bceb-0470469f3919"
    assert _headers(tmp_path, guid=guid)["x-guid"] == guid


def test_random_guid_without_the_flag(tmp_path):
    first = _headers(tmp_path, guid=None)["x-guid"]
    assert first and first != "faeb2edd-6165-453c-bceb-0470469f3919"
