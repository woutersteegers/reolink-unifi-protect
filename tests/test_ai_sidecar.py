"""The bundled AI box sidecar: how the proxy drives it (no Node needed)."""

import argparse
import asyncio
import json
import logging
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientSession
from aiohttp.test_utils import unused_port

from unifi.cams.base import SmartDetectObjectType, UnifiCamBase
from unifi.cams.reolink import Reolink
from unifi.cams.rtsp import RTSPCam
from unifi.core import Core


def make_cam(**over):
    c = RTSPCam.__new__(RTSPCam)
    args = dict(
        reolink_ai_host="cam",
        reolink_ai_user="u",
        reolink_ai_password="p",
        ai_sink_port=8099,
        ai_sidecar=True,
        ai_sidecar_profile="main",
        ai_sidecar_path="/opt/ai-sidecar/index.mjs",
        ai_sidecar_always_on=False,
        ai_classes="person,vehicle,animal",
        ai_min_confidence=0.75,
        ai_confidence_overrides="",
        ai_min_movement=10,
        ai_movement_box_ratio=0.25,
        ai_movement_reports=2,
    )
    args.update(over)
    c.args = argparse.Namespace(**args)
    c.logger = logging.getLogger("test")
    c._ai_active = None
    c._motion_event_ts = None
    c._motion_event_id = 0
    c._smart_snapshots = []
    c._smart_snapshot_files = {}
    return c


def test_state_is_idle_until_a_detection_is_in_progress():
    c = make_cam()

    def state():
        resp = asyncio.run(c._handle_sidecar_state(None))
        return json.loads(resp.text)["active"]

    assert state() is False
    c._ai_active = object()  # the push channel reports a detection
    assert state() is True
    c._ai_active, c._motion_event_ts = None, 123.0  # an event is still open
    assert state() is True


def test_on_demand_env_points_the_sidecar_at_loopback_and_the_main_stream():
    env = make_cam()._camera_sidecar(8099)[1]
    assert env["CAM_IP"] == "cam" and env["CAM_USER"] == "u" and env["CAM_PASS"] == "p"
    assert env["PROFILE"] == "main"
    assert env["SINK_URL"] == "http://127.0.0.1:8099/detections"
    assert env["STATE_URL"] == "http://127.0.0.1:8099/state"
    assert env["AI_MIN_CONFIDENCE"] == "0.75"
    assert env["AI_MOVEMENT_REPORTS"] == "2"


def test_always_on_has_no_state_url_so_the_stream_stays_open():
    env = make_cam(ai_sidecar_always_on=True)._camera_sidecar(8099)[1]
    assert "STATE_URL" not in env


def test_only_the_meaningful_sidecar_lines_are_logged_at_info(caplog):
    c = make_cam()
    with caplog.at_level(logging.DEBUG, logger="test"):
        c._log_sidecar_line("stream on")
        c._log_sidecar_line("[SocketPool] Socket connected")
        c._log_sidecar_line("baichuan session ended: boom")
    levels = {r.getMessage(): r.levelno for r in caplog.records}
    assert levels["AI sidecar: stream on"] == logging.INFO
    assert levels["AI sidecar: [SocketPool] Socket connected"] == logging.DEBUG
    assert levels["AI sidecar: baichuan session ended: boom"] == logging.INFO


def test_real_boxes_replace_the_centred_placeholder_crop(tmp_path):
    c = make_cam()
    placeholder = c.synthetic_tracker_id()  # (0 + 1) * 100
    crop = Path(tmp_path, f"detect_{placeholder}.jpg")
    crop.write_bytes(b"x")
    c._smart_snapshot_files[crop.name] = crop
    c._smart_snapshots = [
        {"trackerID": placeholder, "smartDetectSnapshot": crop.name},
        {"trackerID": 3, "smartDetectSnapshot": "detect_3.jpg"},
    ]
    c._drop_placeholder_crop()
    assert [e["trackerID"] for e in c._smart_snapshots] == [3]
    assert crop.name not in c._smart_snapshot_files and not crop.exists()


def test_dropping_a_placeholder_that_is_not_there_is_a_no_op():
    c = make_cam()
    c._smart_snapshots = [{"trackerID": 3, "smartDetectSnapshot": "detect_3.jpg"}]
    c._drop_placeholder_crop()
    assert len(c._smart_snapshots) == 1


@pytest.mark.parametrize("flag", [True, False])
def test_flag_defaults_parse(flag):
    parser = argparse.ArgumentParser()
    RTSPCam.add_parser(parser.add_subparsers().add_parser("rtsp"))
    ns = parser.parse_args(
        ["rtsp", "-s", "rtsp://x"] + (["--ai-sidecar"] if flag else [])
    )
    assert ns.ai_sidecar is flag
    assert ns.ai_sidecar_profile == "main"
    assert ns.ai_sidecar_always_on is False
    assert ns.ai_sidecar_path == "/opt/ai-sidecar/index.mjs"


class _Stdout:
    def __init__(self, lines):
        self.lines = list(lines)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.lines:
            return self.lines.pop(0)
        await asyncio.sleep(3600)  # the sidecar stays up


class _Proc:
    pid = 42
    returncode = None

    def __init__(self, lines):
        self.stdout = _Stdout(lines)
        self.terminated = False

    def terminate(self):
        self.terminated = True

    async def wait(self):
        return 0


def test_cancelling_the_supervisor_terminates_the_node_process(monkeypatch):
    # A demoted or stopping pod must not leave a stream open on the camera.
    procs = []

    async def fake_exec(*argv, **kw):
        assert argv[0] == "node" and argv[1].endswith("index.mjs")
        assert kw["env"]["PROFILE"] == "main"
        procs.append(_Proc([b"baichuan login OK\n"]))
        return procs[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    c = make_cam(ai_sidecar_path="/opt/ai-sidecar/index.mjs")

    async def scenario():
        task = asyncio.create_task(c._supervise_sidecar(*c._camera_sidecar(8099)))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert len(procs) == 1 and procs[0].terminated


def test_a_missing_node_binary_never_raises_out_of_the_supervisor(monkeypatch):
    async def fake_exec(*a, **kw):
        raise FileNotFoundError("node")

    async def no_sleep(_):
        raise asyncio.CancelledError  # stop after the first failed start

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    c = make_cam(ai_sidecar_path="/nope")

    async def scenario():
        with pytest.raises(asyncio.CancelledError):
            await c._supervise_sidecar(*c._camera_sidecar(8099))

    asyncio.run(scenario())


def _push_cam(**over):
    """A camera wired like test_reolink_push, with the boxes path recorded."""
    c = make_cam(**over)
    c.args.reolink_push_ai = True
    c.args.ai_classes = "person,vehicle,animal"
    c._ai_class_state = {}
    c._ai_last_event_ts = 0.0
    c._sink_last_ts = 0.0
    c._sink_last_boxes_ts = 0.0
    c._ai_active_lead = None
    c.smart_detect_enabled = None
    c.smart_detect_zones = None
    c.smart_exclude_zones = None
    c.events = []

    async def start(object_type=None, descriptors=None, *, frame_wall_ms=None):
        c.events.append(("start", object_type))
        c._motion_event_ts = 1.0

    async def stop():
        c.events.append(("stop",))
        c._motion_event_ts = None

    async def update(descriptors, *, frame_wall_ms=None):
        c.events.append(("update", len(descriptors)))

    async def crop(*a, **k):
        return None

    c.trigger_motion_start, c.trigger_motion_stop = start, stop
    c.trigger_motion_update, c._make_object_crop = update, crop
    return c


BOX = {"type": "person", "confidence": 0.9, "coord": [400, 300, 100, 400]}


def test_on_demand_boxes_never_start_an_event():
    c = _push_cam()
    asyncio.run(c._on_ai_boxes([BOX]))
    assert c.events == []


def test_on_demand_boxes_update_the_running_event_and_empty_reports_do_not_end_it():
    c = _push_cam()
    c._motion_event_ts = 1.0  # started by the push channel
    asyncio.run(c._on_ai_boxes([BOX]))
    asyncio.run(c._on_ai_boxes([]))  # stream warming up / person briefly lost
    assert c.events == [("update", 1)]
    assert c._motion_event_ts == 1.0


def test_on_demand_sidecar_does_not_suppress_the_push_channel():
    c = _push_cam()
    c._sink_last_ts = __import__("time").time()  # sidecar reported a moment ago
    asyncio.run(c._apply_ai_states({"people": True}))
    assert c.events[0][0] == "start"  # an always-on sidecar would have suppressed this


def test_always_on_mode_keeps_the_old_behaviour():
    c = _push_cam(ai_sidecar_always_on=True)
    asyncio.run(c._on_ai_boxes([BOX]))
    assert c.events and c.events[0][0] == "start"  # boxes may start events
    c.events.clear()
    c._motion_event_ts = 1.0
    c._sink_last_boxes_ts = 0.0
    asyncio.run(c._on_ai_boxes([]))
    assert c.events == [("stop",)]  # and end them when the boxes disappear


def test_push_start_resets_the_per_event_crop_bookkeeping():
    c = _push_cam()
    c._ai_crops_made = {7, 8, 9}
    asyncio.run(c._apply_ai_states({"people": True}))
    assert c._ai_crops_made == set()


async def test_ai_settings_is_only_registered_on_loopback(monkeypatch):
    camera = make_cam()
    site = AsyncMock()
    monkeypatch.setattr("unifi.cams.ai_sidecar.web.TCPSite", lambda *a, **k: site)
    for host, exposed in [("0.0.0.0", False), ("127.0.0.1", True), ("::1", True)]:
        await camera._start_ai_sink(host, 8099)
        try:
            paths = {
                route.resource.canonical
                for route in camera.sink_runner.app.router.routes()
            }
            assert ("/settings" in paths) is exposed
            assert {"/state", "/detections"} <= paths
        finally:
            await camera.sink_runner.cleanup()


async def test_another_camera_source_can_supply_a_sidecar(monkeypatch, tmp_path):
    class TestCamera(UnifiCamBase):
        def _camera_sidecar(self, port):
            return ("fixture-sidecar",), {"PORT": str(port)}

        async def get_snapshot(self):
            return tmp_path / "snapshot.jpg"

        async def get_stream_source(self, stream_index):
            return "rtsp://camera/fixture"

        async def _run(self, ws):
            await asyncio.Future()

        async def run(self):
            await asyncio.Future()

    parser = argparse.ArgumentParser()
    TestCamera.add_parser(parser)
    port = unused_port()
    args = parser.parse_args(
        [
            "--ai-sidecar",
            "--ai-sidecar-always-on",
            "--ai-sink-port",
            str(port),
        ]
    )
    args.host, args.token, args.mac, args.cert = (
        "protect",
        "fixture",
        "000000000000",
        "fixture",
    )
    monkeypatch.setattr("ssl.SSLContext.load_cert_chain", lambda *_: None)
    monkeypatch.setattr("unifi.core.websockets.connect", AsyncMock())

    camera = TestCamera(args, logging.getLogger("sidecar-fixture"))
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def supervise(command, env):
        assert command == ("fixture-sidecar",)
        assert env == {"PORT": str(port)}
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    camera._supervise_sidecar = supervise
    camera.trigger_motion_start = AsyncMock()
    task = asyncio.create_task(Core(args, camera, camera.logger).run())
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert camera.sink_runner.addresses == [("127.0.0.1", port)]
        assert camera._ai_expiry_task is None
        root = f"http://127.0.0.1:{port}"
        async with ClientSession() as client:
            async with client.get(root + "/state") as response:
                assert await response.json() == {"active": False}
            async with client.get(root + "/settings") as response:
                assert await response.json() == {}
            settings = {
                "ChangeSmartDetectSettings": {"objectTypes": ["vehicle"], "zones": {}},
                "ChangeSmartMotionSettings": {
                    "objectTypes": ["vehicle"],
                    "sensitivity": 40,
                },
            }
            for i, (name, payload) in enumerate(settings.items()):
                await camera.process_smart_motion_settings(
                    {"functionName": name, "messageId": i, "payload": payload}
                )
            async with client.get(root + "/settings") as response:
                assert await response.json() == settings
            settings["ChangeSmartMotionSettings"] = {"sensitivity": 60}
            await camera.process_smart_motion_settings(
                {
                    "functionName": "ChangeSmartMotionSettings",
                    "messageId": 2,
                    "payload": settings["ChangeSmartMotionSettings"],
                }
            )
            async with client.get(root + "/settings") as response:
                assert await response.json() == settings
            report = {**BOX, "confidence": 0.1, "zones": [4], "track_id": 8}
            async with client.post(
                root + "/detections", json={"boxes": [report]}
            ) as response:
                assert await response.text() == "ok"
        start = camera.trigger_motion_start.await_args
        assert start.args == (SmartDetectObjectType.PERSON,)
        descriptor = start.kwargs["descriptors"][0]
        assert descriptor["coord"] == BOX["coord"]
        assert descriptor["confidenceLevel"] == 10
        assert descriptor["zones"] == [4]
        assert descriptor["trackerID"] == 8
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert stopped.is_set()
    assert camera.sink_runner is None


@pytest.fixture
async def standalone_sink():
    camera = _push_cam(ai_sidecar=False, reolink_ai_host=None)
    camera._init_ai_sidecar()
    camera._session = SimpleNamespace(closed=False)
    camera.get_uptime = lambda: 0.0
    camera.gen_event = lambda name, payload: {"functionName": name, "payload": payload}
    camera.send = AsyncMock()
    camera.ai_settings = {
        "ChangeSmartMotionSettings": {
            "enable": True,
            "zones": {"1": {}, "3": {}, "invalid": None},
        }
    }
    await camera._start_ai_sink("127.0.0.1", 0)
    port = camera.sink_runner.addresses[0][1]
    watcher = camera._ai_expiry_task
    try:
        async with ClientSession() as client:
            yield camera, client, f"http://127.0.0.1:{port}"
    finally:
        await camera._close_ai_sidecar()
        assert watcher.cancelled()


async def wait_for(condition):
    async with asyncio.timeout(2):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.skipif(shutil.which("node") is None, reason="requires Node.js")
async def test_reolink_and_generic_reports_use_the_same_sink(standalone_sink):
    camera, client, url = standalone_sink
    camera.smart_detect_enabled = {"person"}
    camera.smart_detect_zones = camera._parse_zone_map(
        {"4": {"coord": [300, 200, 600, 200, 600, 700, 300, 700]}}
    )
    camera.trigger_motion_start = AsyncMock(wraps=camera.trigger_motion_start)
    camera.trigger_motion_update = AsyncMock(wraps=camera.trigger_motion_update)

    policy = Path(__file__).resolve().parents[1] / "deploy/ai-sidecar/box-policy.mjs"
    node = await asyncio.create_subprocess_exec(
        "node",
        "--input-type=module",
        "-e",
        """
const { createBoxReporter } = await import(process.argv[1]);
const report = createBoxReporter(process.argv[2], false, { AI_MIN_MOVEMENT: "0" });
await report([{type: "person", confidence: 0.2, coord: [400, 300, 100, 400]}]);
await report([{type: "person", confidence: 0.9, coord: [400, 300, 100, 400]}]);
""",
        policy.as_uri(),
        url + "/detections",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await asyncio.wait_for(node.communicate(), timeout=5)
    assert node.returncode == 0, stderr.decode()
    assert camera.trigger_motion_start.await_count == 1
    first = camera.trigger_motion_start.await_args.kwargs["descriptors"][0]
    assert (first["confidenceLevel"], first["zones"], first["trackerID"]) == (
        90,
        [4],
        1,
    )

    async with client.post(
        url + "/detections",
        json={"boxes": [{**BOX, "confidence": 0.2, "zones": ["7"], "track_id": 8}]},
    ) as response:
        assert response.status == 200
    second = camera.trigger_motion_update.await_args.args[0][0]
    assert (second["confidenceLevel"], second["zones"], second["trackerID"]) == (
        20,
        [7],
        8,
    )


async def test_standalone_motion_validates_reconciles_and_expires_zones(
    standalone_sink,
):
    camera, client, url = standalone_sink
    async with client.post(url + "/motion", json={"zones": [3]}) as response:
        assert response.status == 400
    for zones in (["1", "invalid", "unknown", "1"], ["1"], ["3"]):
        async with client.post(url + "/motion", json={"zones": zones}) as response:
            assert response.status == 200

    events = [call.args[0] for call in camera.send.await_args_list]
    assert [event["functionName"] for event in events] == ["EventSmartMotion"] * 3
    payloads = [event["payload"] for event in events]
    assert [payload["edgeType"] for payload in payloads] == ["start", "stop", "start"]
    assert payloads[0]["levels"] == {"1": 100}
    assert payloads[2]["levels"] == {"3": 100}
    assert payloads[1]["clockBestWall"] == payloads[0]["clockWall"]

    camera._sidecar_motion_seen = time.monotonic() - 5
    await wait_for(lambda: camera.send.await_count == 4)
    assert camera.send.await_args.args[0]["payload"]["edgeType"] == "stop"
    assert not camera._sidecar_motion.started


async def test_silent_detector_expires_only_its_own_smart_event(standalone_sink):
    camera, client, url = standalone_sink
    async with client.post(url + "/detections", json={"boxes": [BOX]}) as response:
        assert response.status == 200
    assert camera.events[0][0] == "start"
    camera._sink_last_boxes_ts = time.monotonic() - 2.5
    await wait_for(lambda: not camera._motion_event_ts)
    assert camera.events[-1] == ("stop",)

    async with client.post(url + "/detections", json={"boxes": [BOX]}) as response:
        assert response.status == 200
    # A camera event replaces the detector's event while the detector is silent.
    camera._motion_event_id += 1
    camera._sink_last_boxes_ts = time.monotonic() - 2.5
    await wait_for(lambda: camera._ai_event_owner is None)
    assert camera._motion_event_ts
    assert camera.events[-1][0] == "start"
    async with client.post(url + "/detections", json={"boxes": []}) as response:
        assert response.status == 200
    assert camera._motion_event_ts


async def test_native_reolink_can_enable_the_shared_legacy_motion_api():
    camera = Reolink.__new__(Reolink)
    camera.logger = logging.getLogger("legacy-motion-fixture")
    camera._init_ai_sidecar()
    parser = argparse.ArgumentParser()
    Reolink.add_parser(parser)
    camera.args = parser.parse_args(
        [
            "--username",
            "fixture",
            "--password",
            "fixture",
            "--http-bind-address",
            "127.0.0.1",
            "--http-api",
            str(unused_port()),
            "--ai-sink-port",
            str(unused_port()),
        ]
    )
    camera.trigger_motion_start = AsyncMock()
    camera.trigger_motion_stop = AsyncMock()
    try:
        await camera._start_http_services()
        async with ClientSession() as client:
            for edge in ("start", "stop"):
                url = f"http://127.0.0.1:{camera.args.http_api}/{edge}_motion"
                async with client.get(url) as response:
                    assert response.status == 200
                    assert await response.text() == "ok"
        camera.trigger_motion_start.assert_awaited_once_with()
        camera.trigger_motion_stop.assert_awaited_once_with()
        assert camera.sink_runner.addresses == [("127.0.0.1", camera.args.ai_sink_port)]
    finally:
        await camera._close_ai_sidecar()
    assert camera._motion_api_runner is camera.sink_runner is None
