"""Exercise Protect messages through the real Eufy adapter with a local SDK fixture."""

import argparse
import asyncio
import json
import shutil
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
import pytest

from unifi.cams import eufy

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="requires Node.js")


@pytest.fixture
def camera(tmp_path, monkeypatch, unused_tcp_port):
    (tmp_path / "camera-id").write_text("fixture")
    (tmp_path / "eufy-session.json").write_text("{}")
    sdk = tmp_path / "sdk.mjs"
    sdk.write_text("""
import { EventEmitter } from "node:events";
import { appendFileSync, existsSync } from "node:fs";
export const LoginStatus = { Ok: 0 };
export class FileSessionStore {
  load() { return { accountUserId: "fixture", openudid: "fixture" }; }
}
const log = new URL("writes", import.meta.url);
const light = {
  isOn: false,
  async on() { appendFileSync(log, "on\\n"); this.isOn = true; },
  async off() { appendFileSync(log, "off\\n"); this.isOn = false; },
};
if (existsSync(new URL("read-only", import.meta.url))) delete light.off;
export class EufyMega extends EventEmitter {
  async login() { return { status: LoginStatus.Ok }; }
  async getDevice() {
    if (existsSync(new URL("app-on", import.meta.url))) {
      setTimeout(() => {
        light.isOn = true;
        this.emit("propertyChanged");
        this.emit("propertyChanged");
      }, 100);
    }
    if (existsSync(new URL("app-cycle", import.meta.url))) {
      const on = light.on.bind(light);
      light.on = async () => {
        await on();
        setTimeout(() => {
          light.isOn = false;
          this.emit("propertyChanged");
          light.isOn = true;
          this.emit("propertyChanged");
        }, 50);
      };
    }
    return { light: () => light };
  }
  async disconnect() {}
}
""")

    @asynccontextmanager
    async def managed_input(source, configure_video):
        async with eufy.sdk_source(source, try_native=False):
            configure_video("h264", 15, ((1920, 1080), (640, 360)))
            yield "high", "low"

    monkeypatch.setattr(eufy, "managed_input", managed_input)
    parser = argparse.ArgumentParser()
    eufy.EufyCam.add_parser(parser)
    cam = eufy.EufyCam.__new__(eufy.EufyCam)
    cam.args = parser.parse_args(
        [
            "--eufy-state-dir",
            str(tmp_path),
            "--eufy-sdk",
            str(sdk),
            "--eufy-port",
            str(unused_tcp_port),
        ]
    )
    cam.logger = Mock()
    cam._msg_id = 0
    cam.send = AsyncMock()
    return cam


async def activate(camera, seconds):
    await camera.process(
        json.dumps(
            {
                "functionName": "TurnOnColorNightVision",
                "messageId": 7,
                "responseExpected": False,
                "payload": {"spotlightDuration": seconds},
            }
        ).encode()
    )


async def wait_for_state(camera, expected):
    url = f"http://127.0.0.1:{camera.args.eufy_port}/healthz"
    async with asyncio.timeout(4), aiohttp.ClientSession() as session:
        while True:
            async with session.get(url) as response:
                health = await response.json()
            assert health["spotlight"] is True
            if health["lightOn"] is expected:
                return
            await asyncio.sleep(0.025)


async def test_protect_spotlight_renews_timer_and_turns_off_on_shutdown(
    camera, tmp_path
):
    writes = tmp_path / "writes"
    async with camera.adapter(camera.args):
        flags = await camera.get_feature_flags()
        assert flags["flash"] and flags["hasFlash"] and flags["flashRange"] == 10
        await activate(camera, 1)
        await wait_for_state(camera, True)
        await asyncio.sleep(0.5)
        await activate(camera, 1)
        await asyncio.sleep(0.65)
        assert writes.read_text().splitlines() == ["on"]
        await wait_for_state(camera, False)
        assert writes.read_text().splitlines() == ["on", "off"]
        await activate(camera, 0)
        await wait_for_state(camera, True)
    assert writes.read_text().splitlines() == ["on", "off", "on", "off"]


@pytest.mark.parametrize("enabled", [True, False])
async def test_spotlight_requires_writable_sdk_and_permission(
    camera, tmp_path, enabled
):
    if enabled:
        (tmp_path / "read-only").touch()
    camera.args.camera_features = {"flash": enabled}
    async with camera.adapter(camera.args):
        flags = await camera.get_feature_flags()
        assert not flags.get("flash") and not flags.get("hasFlash")
        await activate(camera, 1)
    assert not (tmp_path / "writes").exists()


async def test_protect_duration_precedence(camera):
    writer = Mock(drain=AsyncMock())
    writer.is_closing.return_value = False
    camera.args.eufy_spotlight = writer
    camera.args.spotlight = True
    await activate(camera, 0)
    await camera.process(
        json.dumps(
            {
                "functionName": "ChangeIspSettings",
                "messageId": 8,
                "responseExpected": True,
                "payload": {"spotlightDuration": 45, "colorNightVision": True},
            }
        ).encode()
    )
    await activate(camera, 0)
    await activate(camera, 7)
    assert [call.args[0] for call in writer.write.call_args_list] == [
        b"spotlight 15\n",
        b"spotlight 45\n",
        b"spotlight 7\n",
    ]


async def change_light(camera, **settings):
    writer = camera.args.eufy_spotlight
    writer.write(f"changeLightSettings {json.dumps(settings)}\n".encode())
    await writer.drain()


async def test_virtual_light_manual_and_timed_control(camera, tmp_path):
    writes = tmp_path / "writes"
    async with camera.adapter(camera.args):
        await change_light(camera, mode="off")
        await change_light(camera, isLedForceOn="false")
        await change_light(camera, isLedForceOn=True, ledDuration=-1)
        await change_light(camera, isLedForceOn=True, ledDuration=200)
        await wait_for_state(camera, True)
        await change_light(camera, isLedForceOn=True, ledDuration=0)
        await asyncio.sleep(0.35)
        assert writes.read_text().splitlines() == ["on"]
        await change_light(camera, isLedForceOn=False)
        await wait_for_state(camera, False)
        await change_light(camera, isLedForceOn=True, ledDuration=200)
        await wait_for_state(camera, True)
        await wait_for_state(camera, False)
    assert writes.read_text().splitlines() == ["on", "off", "on", "off"]


async def test_virtual_light_reports_app_changes_and_accepts_off(
    camera, tmp_path, capsys
):
    (tmp_path / "app-on").touch()
    async with camera.adapter(camera.args):
        await wait_for_state(camera, True)
        await change_light(camera, isLedForceOn=False)
        await wait_for_state(camera, False)
    assert (tmp_path / "writes").read_text().splitlines() == ["off"]
    events = [
        json.loads(line)["body"]["state"]
        for line in capsys.readouterr().err.splitlines()
        if '"event":"lightEvent"' in line
    ]
    assert events == ["off", "on", "off"]


async def test_app_cycle_cancels_pending_shutoff(camera, tmp_path):
    (tmp_path / "app-cycle").touch()
    async with camera.adapter(camera.args):
        await change_light(camera, isLedForceOn=True, ledDuration=200)
        await wait_for_state(camera, True)
        await asyncio.sleep(0.35)
        await wait_for_state(camera, True)
    # Neither the old timer nor adapter shutdown should undo the app's ON.
    assert (tmp_path / "writes").read_text().splitlines() == ["on"]


@pytest.fixture
def floodlight_factory(monkeypatch):
    factory = Mock()
    monkeypatch.setitem(
        sys.modules, "unifi.floodlight", SimpleNamespace(Floodlight=factory)
    )
    return factory


async def test_floodlight_bridge(camera, tmp_path, floodlight_factory):
    # Drive the input callback with a real adapter and observe SDK-side events.
    events = asyncio.Queue()
    ready = asyncio.get_running_loop().create_future()

    async def run(set_light):
        ready.set_result(set_light)
        await asyncio.Future()

    floodlight_factory.return_value = Mock(run=run, report=events.put_nowait)
    args = camera.args
    args.eufy_floodlight_cert = tmp_path / "light.pem"
    args.eufy_floodlight_click_to_adopt = True
    (tmp_path / "app-on").touch()
    async with asyncio.timeout(8), camera.adapter(args):
        floodlight_factory.assert_called_once_with(
            args,
            cert=args.eufy_floodlight_cert,
            state_dir=tmp_path,
            controller_cert=None,
            click_to_adopt=True,
        )
        switch = await ready
        assert await events.get() is False
        assert await events.get() is True
        assert await switch(False, 0)
        assert await events.get() is False
        assert await switch(True, 200)
        assert await events.get() is True
        assert await events.get() is False
    assert (tmp_path / "writes").read_text().splitlines() == ["off", "on", "off"]


async def test_read_only_input_never_advertises_light(
    camera, tmp_path, floodlight_factory
):
    (tmp_path / "read-only").touch()
    light = Mock(run=AsyncMock())
    floodlight_factory.return_value = light
    camera.args.eufy_floodlight_cert = tmp_path / "light.pem"
    async with camera.adapter(camera.args):
        light.run.assert_not_called()
