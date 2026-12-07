import argparse
import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer, unused_port

from unifi.cams import detection_sink
from unifi.cams.base import SmartDetectObjectType, UnifiCamBase
from unifi.cams.rtsp import RTSPCam
from unifi.core import Core
from unifi.external_motion import MotionReporter
from unifi.clock_sync import FRAME


@pytest.fixture
def camera():
    cam = RTSPCam.__new__(RTSPCam)
    cam.args = SimpleNamespace(external_detector=True)
    cam._detector_settings = {}
    cam._recording_clock = None
    cam.stream_source = {
        "video1": "rtsp://camera/high", "video2": "rtsp://camera/low",
        "video3": "rtsp://camera/low",
    }
    cam._external_motion = MotionReporter(cam)
    cam._external_motion_session = None
    cam._external_motion_lock = asyncio.Lock()
    cam._external_detection_lock = asyncio.Lock()
    cam._external_motion_seen = 0.0
    cam._session = SimpleNamespace(closed=False)
    cam.logger = logging.getLogger(__name__)
    cam.get_uptime = lambda: 1
    cam.gen_event = lambda name, payload: (name, payload)
    cam.gen_response = lambda *args, **kwargs: None
    cam.send = AsyncMock()
    return cam


@pytest.fixture
async def client(camera):
    app = web.Application()
    app.router.add_get("/state", camera._handle_sidecar_state)
    app.router.add_get("/settings", camera._handle_detector_settings)
    app.router.add_post("/motion", camera._handle_external_motion)
    app.router.add_post("/detections", camera._handle_detections)
    app.router.add_get("/streams", camera._handle_detector_streams)
    async with TestClient(TestServer(app)) as client:
        yield client


async def test_settings_returns_latest_protect_payloads(camera, client):
    motion = {"enable": True, "zones": {"driveway": {}}}
    smart = {"zones": {"driveway": {"sensitivity": 50, "objectTypes": ["vehicle"]}}}
    await camera.process_smart_motion_settings(
        {"functionName": "ChangeSmartMotionSettings", "messageId": 1, "payload": {"enable": False}}
    )
    await camera.process_smart_motion_settings(
        {"functionName": "ChangeSmartMotionSettings", "messageId": 2, "payload": motion}
    )
    await camera.process_smart_motion_settings(
        {"functionName": "ChangeSmartDetectSettings", "messageId": 3, "payload": smart}
    )

    async with client.get("/settings") as response:
        assert response.status == 200
        assert await response.json() == {
            "ChangeSmartMotionSettings": motion,
            "ChangeSmartDetectSettings": smart,
            "zones": {
                "motion": [{"id": "driveway"}],
                "smart": [{"id": "driveway", "sensitivity": 50, "objectTypes": ["vehicle"]}],
                "smartExclude": [],
            },
        }


@pytest.mark.parametrize("body", [[], {}, {"zones": "driveway"}, {"zones": [42]}])
async def test_motion_rejects_invalid_zone_reports(camera, client, body):
    async with client.post("/motion", json=body) as response:
        assert response.status == 400
    camera.send.assert_not_awaited()


def sent_edges(camera):
    return [
        (name, payload["edgeType"], payload.get("levels"))
        for call in camera.send.await_args_list
        for name, payload in call.args
    ]


async def test_motion_reconciles_configured_zones(camera, client):
    settings = {"enable": True, "zones": {"driveway": {}, "walkway": {}}}
    camera._detector_settings["ChangeSmartMotionSettings"] = settings

    async def report(zones):
        async with client.post("/motion", json={"zones": zones}) as response:
            assert response.status == 200

    await report(["driveway", "unknown", "driveway"])
    await report(["driveway"])
    await report(["walkway"])
    settings["enable"] = False
    await report(["walkway"])

    assert sent_edges(camera) == [
        ("EventSmartMotion", "start", {"driveway": 100}),
        ("EventSmartMotion", "stop", None),
        ("EventSmartMotion", "start", {"walkway": 100}),
        ("EventSmartMotion", "stop", None),
    ]
    assert camera._external_motion.started == {}


async def test_motion_expires_after_five_seconds(camera, client, monkeypatch):
    camera._detector_settings["ChangeSmartMotionSettings"] = {
        "enable": True, "zones": {"driveway": {}}
    }
    async with client.post("/motion", json={"zones": ["driveway"]}) as response:
        assert response.status == 200
    seen = camera._external_motion_seen
    ticks = iter((seen + 5, seen + 6))
    clock = SimpleNamespace(monotonic=lambda: seen)

    async def tick(interval):
        assert interval == 1
        now = next(ticks, None)
        if now is None:
            raise asyncio.CancelledError
        assert list(camera._external_motion.started) == ["driveway"]
        clock.monotonic = lambda: now

    monkeypatch.setattr(detection_sink, "time", clock)
    monkeypatch.setattr(detection_sink, "asyncio", SimpleNamespace(sleep=tick))
    with pytest.raises(asyncio.CancelledError):
        await camera._expire_external_motion()

    assert sent_edges(camera)[-1] == ("EventSmartMotion", "stop", None)
    assert camera._external_motion.started == {}


async def test_external_detection_keeps_detector_zone_selection(camera, client):
    camera._recording_clock = SimpleNamespace(match=AsyncMock(return_value=123))
    camera._on_external_boxes = AsyncMock()
    async with client.post("/detections", json={
        "recordingSession": "a" * 32, "captureTimeUs": 42,
        "boxes": [{"zones": ["2", 2, "3"], "type": "vehicle", "confidence": 0.2}],
    }) as response:
        assert response.status == 200
        assert response.headers["X-Detection-Outcome"] == "matched_frame"
    camera._on_external_boxes.assert_awaited_once_with(
        [{"zones": ["2", "3"], "type": "vehicle", "confidence": 0.2}],
        frame_wall_ms=123, snapshot_reference=None,
    )


@pytest.mark.parametrize("zones", [[], ["unknown"], [True], ["-1"], "1"])
async def test_external_detection_rejects_invalid_zone_ids(camera, client, zones):
    async with client.post("/detections", json={"boxes": [{"zones": zones}]}) as response:
        assert response.status == 400


async def test_external_smart_event_expires_without_an_empty_report(camera, monkeypatch):
    camera._external_detection_lock = asyncio.Lock()
    camera._motion_event_ts = 100.0
    camera._box_event_lead = "vehicle"
    camera._external_boxes_seen = 100.0
    camera.trigger_motion_stop = AsyncMock()
    ticks = iter((102.25, 102.5))
    started = camera._box_event_lead
    clock = SimpleNamespace(monotonic=lambda: 100.0)

    async def tick(interval):
        assert interval == 0.25
        now = next(ticks, None)
        if now is None:
            raise asyncio.CancelledError
        assert camera._box_event_lead == started
        camera.trigger_motion_stop.assert_not_awaited()
        clock.monotonic = lambda: now

    monkeypatch.setattr(detection_sink, "time", clock)
    monkeypatch.setattr(detection_sink, "asyncio", SimpleNamespace(sleep=tick))
    with pytest.raises(asyncio.CancelledError):
        await camera._expire_external_detections()

    camera.trigger_motion_stop.assert_awaited_once()
    assert camera._box_event_lead is None


JPEG = b"\xff\xd8image\xff\xd9"


@pytest.mark.parametrize(
    ("status", "content_type", "body", "success"),
    [
        (200, "image/jpeg", JPEG, True),
        (200, "text/plain", JPEG, False),
        (200, "image/jpeg", b"invalid", False),
        (200, "image/jpeg", b"\xff\xd8" + b"x" * (4 * 1024 * 1024) + b"\xff\xd9", False),
        (503, "image/jpeg", JPEG, False),
    ],
)
async def test_fetch_detector_frame(camera, tmp_path, status, content_type, body, success):
    async def frame(request):
        assert request.match_info["reference"] == "12345"
        return web.Response(status=status, content_type=content_type, body=body)

    app = web.Application()
    app.router.add_get("/frame/{reference}", frame)
    destination = tmp_path / "frame.jpg"
    destination.write_bytes(b"original")
    async with TestServer(app, host="127.0.0.1") as server:
        camera.args.detector_thumbnail_port = server.port
        assert await camera._fetch_detector_frame(12345, destination) is success
    assert destination.read_bytes() == (JPEG if success else b"original")


async def test_fetch_detector_frame_handles_connection_failure(camera, tmp_path):
    async with TestServer(web.Application(), host="127.0.0.1") as server:
        camera.args.detector_thumbnail_port = server.port

    destination = tmp_path / "frame.jpg"
    assert not await camera._fetch_detector_frame(12345, destination)
    assert not destination.exists()

async def test_stock_sink_still_accepts_epoch_milliseconds(camera, client):
    camera.args.external_detector = False
    camera._on_ai_boxes = AsyncMock()
    boxes = [{"type": "vehicle"}]

    async with client.post("/detections", json={"boxes": boxes, "frameWallMs": 123456}) as response:
        assert response.status == 200
        assert "X-Detection-Outcome" not in response.headers
    camera._on_ai_boxes.assert_awaited_once_with(boxes, frame_wall_ms=123456)

    async with client.post("/detections", json={"boxes": boxes, "frameWallMs": True}) as response:
        assert response.status == 400


@pytest.mark.parametrize("external", [True, False], ids=["external", "stock"])
async def test_box_event_reclassification_preserves_time_and_crops(camera, client, external):
    camera._init_detection_sink()
    camera.args.external_detector = external
    camera.args.ai_classes = "person,vehicle"
    camera.args.ai_min_confidence = 0.5
    camera.args.ai_confidence_overrides = ""
    camera.smart_detect_enabled = None
    camera._motion_event_ts = None
    camera._motion_event_id = 0
    camera._smart_snapshots = []
    camera._filter_stationary = lambda boxes: boxes
    camera._enrich_only = lambda: False
    camera._drop_placeholder_crop = lambda: None
    camera.smart_zones_containing = lambda *_: ["2"]
    camera._make_object_crop = AsyncMock()
    camera._make_external_crop = AsyncMock()
    camera._request_tasks = set()
    camera._recording_clock = SimpleNamespace(match=AsyncMock(side_effect=lambda _, stamp: stamp))
    events = []

    async def start(kind, descriptors, *, frame_wall_ms, snapshot_fetch, from_sidecar):
        box, = descriptors
        events.append(("start", kind.value, frame_wall_ms, box["zones"], box["confidenceLevel"], box["trackerID"]))
        assert (snapshot_fetch is not None) == external
        camera._motion_event_ts = 1
        camera._motion_event_id += 1

    async def stop(*, from_sidecar=False):
        events.append(("stop",))
        camera._motion_event_ts = None
        camera._smart_snapshots = []

    async def update(descriptors, *, frame_wall_ms):
        events.append(("update", frame_wall_ms))

    camera.trigger_motion_start = start
    camera.trigger_motion_stop = stop
    camera.trigger_motion_update = update

    async def report(kind, confidence, stamp):
        box = {"type": kind, "confidence": confidence, "coord": [120, 240, 310, 180], "zones": ["3"]}
        boxes = [{"type": "unknown", "coord": box["coord"]}, {"type": kind, "coord": [120]}, box]
        if kind == "person":
            box["track_id"] = 42
        payload = {"boxes": boxes}
        if external:
            payload.update(recordingSession="a" * 32, captureTimeUs=stamp, frameReadNs=stamp + 10)
        else:
            payload["frameWallMs"] = stamp
        async with client.post("/detections", json=payload) as response:
            assert response.status == 200

    await report("vehicle", None, 1000)
    crops = [{"trackerID": 9000}]
    camera._smart_snapshots = crops
    await report("vehicle", .1, 1100)
    await report("vehicle", .9, 1120)
    await report("person", .9, 1200)

    zones = [3] if external else [2]
    expected = [("start", "vehicle", 1000, zones, 80, 9002)]
    if external:
        expected.append(("update", 1100))
    assert events == [*expected, ("update", 1120), ("stop",), ("start", "person", 1200, zones, 90, 42)]
    assert camera._smart_snapshots == crops
    await asyncio.sleep(0)
    coord = [120, 240, 310, 180]
    if external:
        assert [call.args for call in camera._make_external_crop.await_args_list] == [
            (9002, "vehicle", coord, 1010, 1000, 1),
            (42, "person", coord, 1210, 1200, 2),
        ]
        camera._make_object_crop.assert_not_awaited()
    else:
        assert [call.args for call in camera._make_object_crop.await_args_list] == [
            (9002, "vehicle", coord), (42, "person", coord),
        ]
        camera._make_external_crop.assert_not_awaited()


@pytest.mark.parametrize("external", [True, False], ids=["external", "stock"])
async def test_detection_response_when_box_processing_fails(camera, client, external):
    camera.args.external_detector = external
    process_boxes = AsyncMock(side_effect=RuntimeError("Protect send failed"))
    if external:
        camera._on_external_boxes = process_boxes
    else:
        camera._on_ai_boxes = process_boxes
    boxes = [{"type": "vehicle"}]
    report = {"boxes": boxes}
    if external:
        clock = camera._recording_clock = SimpleNamespace(match=AsyncMock(return_value=123456))
        report.update(recordingSession="a" * 32, captureTimeUs=42)
    else:
        report["frameWallMs"] = 123456

    async with client.post("/detections", json=report) as response:
        assert response.status == (500 if external else 200)
        assert await response.text() == ("Failed to process detection report" if external else "ok")
        assert "X-Detection-Outcome" not in response.headers
    if external:
        clock.match.assert_awaited_once_with("a" * 32, 42)
        process_boxes.assert_awaited_once_with(boxes, frame_wall_ms=123456, snapshot_reference=None)
    else:
        process_boxes.assert_awaited_once_with(boxes, frame_wall_ms=123456)


@pytest.mark.parametrize("report", [
    {"captureTimeUs": 42},
    {"recordingSession": None, "captureTimeUs": None},
    {"recordingSession": "b" * 32, "pts": 42},
    {"recordingSession": "b" * 32, "captureTimeUs": 42, "frameWallMs": 123456},
    {"recordingSession": "b" * 32, "captureTimeUs": 1 << 53},
    {"recordingSession": "b" * 32, "rtpTimestamp": 42},
])
async def test_external_sink_rejects_invalid_or_partial_timing(client, report):
    async with client.post("/detections", json={**report, "boxes": [{}]}) as response:
        assert response.status == 400


async def test_untimed_boxes_use_arrival_time(camera, client, monkeypatch):
    now = 1_780_000_000_123_456_789
    received = asyncio.Event()

    def clock():
        received.set()
        return now

    monkeypatch.setattr(detection_sink, "time", SimpleNamespace(time_ns=clock))
    camera._recording_clock = SimpleNamespace(match=AsyncMock(return_value=123))
    camera._on_external_boxes = AsyncMock()
    boxes = [{"type": "vehicle"}]

    # Confirm the timestamp is captured before the report can be processed.
    async with camera._external_detection_lock:
        request = asyncio.create_task(client.post("/detections", json={"boxes": boxes}))
        await asyncio.wait_for(received.wait(), 1)
        now += 1_000_000_000

    async with await request as response:
        assert response.status == 200
        assert response.headers["X-Detection-Outcome"] == "arrival_time"
    camera._recording_clock.match.assert_not_awaited()
    camera._on_external_boxes.assert_awaited_once_with(
        boxes, frame_wall_ms=1_780_000_000_123, snapshot_reference=None,
    )


@pytest.mark.parametrize("has_clock", [False, True])
async def test_exact_report_never_falls_back_to_arrival_time(camera, client, has_clock):
    camera._on_external_boxes = AsyncMock()
    if has_clock:
        camera._recording_clock = SimpleNamespace(match=AsyncMock(return_value=None))
    async with client.post("/detections", json={
        "boxes": [{"type": "vehicle"}],
        "recordingSession": "b" * 32,
        "captureTimeUs": 42,
    }) as response:
        assert response.status == 204
        assert response.headers["X-Detection-Outcome"] == "unmatched_frame"
    camera._on_external_boxes.assert_not_awaited()


async def test_detector_discovery_returns_available_sources(camera, client):
    camera._recording_clock = detection_sink.RecordingRtpClock()
    camera._recording_clock.reset(b"a" * 16)
    camera._recording_clock.last_timed_frame = detection_sink.time.monotonic()
    async with client.get("/streams") as response:
        assert response.status == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert await response.json() == {
            "streams": {"high": "rtsp://camera/high", "low": "rtsp://camera/low"},
            "recordingSession": (b"a" * 16).hex(),
            "timing": "ready",
        }

    camera.stream_source["video2"] = "rtsps://camera/medium"
    async with client.get("/streams") as response:
        assert (await response.json())["streams"]["medium"] == "rtsps://camera/medium"

    camera._stream_profile = {"video1": None, "video2": {}, "video3": {}}
    camera.stream_source["video2"] = "http://camera/medium"
    async with client.get("/streams") as response:
        assert (await response.json())["streams"] == {"low": "rtsp://camera/low"}

    for path in ("/videohigh", "/videomed", "/videolow"):
        async with client.get(path) as response:
            assert response.status == 404


async def test_capture_time_resolves_only_a_frame_written_in_this_session():
    clock = detection_sink.RecordingRtpClock()
    session = b"a" * 16
    clock.reset(session)
    assert not clock.ready
    pending = asyncio.create_task(clock.match(session.hex(), 1234500))
    await asyncio.sleep(0)
    clock.datagram_received(FRAME.pack(b"b" * 16, 1234500, 123456), None)
    assert not pending.done()
    clock.datagram_received(FRAME.pack(session, 1234500, 123456), None)
    assert clock.ready
    assert await pending == 123456
    assert await clock.match(session.hex(), 1234500) is None
    clock.reset(b"b" * 16)
    assert await clock.match(session.hex(), 1234500) is None


async def test_rejects_ambiguous_capture_times():
    clock = detection_sink.RecordingRtpClock()
    session = b"a" * 16
    clock.reset(session)
    for pts, stamp in [(100, 1234500), (102, 1236000)]:
        clock.datagram_received(FRAME.pack(session, stamp, 123000 + pts), None)
    assert await clock.match(session.hex(), 1235250) is None


async def test_detector_discovery_keeps_urls_when_timing_is_unavailable(camera, client, monkeypatch):
    now = 0
    monkeypatch.setattr(detection_sink, "time", SimpleNamespace(monotonic=lambda: now))
    clock = camera._recording_clock = detection_sink.RecordingRtpClock()
    session = b"a" * 16
    streams = {"high": "rtsp://camera/high", "low": "rtsp://camera/low"}

    async def check(timing, session_id=None):
        async with client.get("/streams") as response:
            assert response.status == 200
            assert await response.json() == {
                "streams": streams, "timing": timing, "recordingSession": session_id,
            }

    await check("starting")
    clock.reset(session)
    now = detection_sink.RTP_TIMING_STARTUP_SECONDS - 1
    await check("starting")
    now += 1
    await check("unavailable")

    clock.datagram_received(FRAME.pack(session, 123200, 123456), None)
    await check("ready", session.hex())
    now += detection_sink.MAX_FRAME_AGE + 1
    await check("unavailable")
    clock.reset(b"b" * 16)
    await check("starting")


async def test_only_stock_rtsp_listeners_use_http_bind_address(monkeypatch, tmp_path):
    base_parser = argparse.ArgumentParser()
    UnifiCamBase.add_parser(base_parser)
    assert not hasattr(base_parser.parse_args([]), "http_bind_address")

    monkeypatch.setattr("ssl.SSLContext.load_cert_chain", lambda *_: None)
    monkeypatch.setattr("unifi.cams.rtsp.tempfile.mkdtemp", lambda: str(tmp_path))
    parser = argparse.ArgumentParser()
    RTSPCam.add_parser(parser)
    args = parser.parse_args([
        "--source", "rtsp://camera/high", "--snapshot-url", "http://camera/snapshot",
        "--http-bind-address", "127.0.0.1",
        "--http-api", str(unused_port()), "--ai-sink-port", str(unused_port()),
    ])
    args.cert = "unused.pem"
    stock = RTSPCam(args, logging.getLogger("stock_rtsp"))
    try:
        await stock.run()
        assert stock.runner.addresses == [("127.0.0.1", args.http_api)]
        assert stock.sink_runner.addresses == [("127.0.0.1", args.ai_sink_port)]
        stock._on_ai_boxes = AsyncMock()
        async with ClientSession() as client:
            root = f"http://127.0.0.1:{args.ai_sink_port}"
            async with client.get(root + "/state") as response:
                assert await response.json() == {"active": False}
            boxes = [{"type": "vehicle", "coord": [100, 100, 200, 200]}]
            async with client.post(root + "/detections", json={"boxes": boxes}) as response:
                assert response.status == 200
                assert await response.text() == "ok"
            async with client.post(root + "/detections", json={"boxes": []}) as response:
                assert response.status == 200
            async with client.post(root + "/detections", json={
                "boxes": boxes, "recordingSession": "a" * 32, "captureTimeUs": 42,
            }) as response:
                assert response.status == 204
                assert response.headers["X-Detection-Outcome"] == "unmatched_frame"
            stock._on_ai_boxes.assert_any_await(boxes, frame_wall_ms=None)
            stock._on_ai_boxes.assert_awaited_with([], frame_wall_ms=None)
            assert stock._on_ai_boxes.await_count == 2
    finally:
        await stock.close()
    assert stock.sink_runner is None

    args.external_detector = True
    args.http_bind_address = "0.0.0.0"
    args.ai_sink_port = unused_port()
    external = RTSPCam(args, logging.getLogger("external_rtsp"))
    try:
        args.ai_sidecar = True
        with pytest.raises(ValueError, match="choose either a bundled or an external detector"):
            await external.start_detector()
        assert external.sink_runner is None
        assert external._recording_clock is None

        args.ai_sidecar = False
        await external.start_detector()
        assert external.sink_runner.addresses == [("127.0.0.1", args.ai_sink_port)]
        await external.close()
        async with ClientSession() as client:
            async with client.get(f"http://127.0.0.1:{args.ai_sink_port}/state") as response:
                assert await response.json() == {"active": False}
    finally:
        await external.close_detector()


async def test_native_input_serves_external_reports_without_rtsp_camera(monkeypatch, tmp_path):
    class NativeCamera(UnifiCamBase):
        async def get_stream_source(self, stream_index):
            return "rtsp://camera/high" if stream_index == "video1" else "rtsp://camera/low"

        async def get_snapshot(self):
            return tmp_path / "snapshot.jpg"

    monkeypatch.setattr("ssl.SSLContext.load_cert_chain", lambda *_: None)
    parser = argparse.ArgumentParser()
    NativeCamera.add_parser(parser)
    port = unused_port()
    args = parser.parse_args(["--detector", "external", "--detector-events", "detect", "--ai-sink-port", str(port)])
    args.cert = "unused.pem"
    args.host = "127.0.0.1"
    args.token = "fixture"
    args.mac = "021122334455"
    logger = logging.getLogger("native_camera")
    camera = NativeCamera(args, logger)
    camera.get_base_ffmpeg_args = lambda _, **kw: "-avoid_negative_ts disabled"
    camera.trigger_motion_start = AsyncMock()
    camera._make_external_crop = AsyncMock()

    ready = asyncio.Event()

    async def recv():
        ready.set()
        await asyncio.Future()

    camera.init_adoption = AsyncMock()
    ws = SimpleNamespace(recv=recv, closed=False)
    monkeypatch.setattr("unifi.core.websockets.connect", AsyncMock(return_value=ws))
    task = asyncio.create_task(Core(args, camera, logger).run())
    try:
        await asyncio.wait_for(ready.wait(), 2)
        pipeline = await camera.video_command("video1", "example")
        assert "--ffmpeg-command" in pipeline
        clock = camera._recording_clock
        session = clock.session.hex()
        clock.datagram_received(FRAME.pack(clock.session, 123200, 123456), None)
        async with ClientSession() as client:
            root = f"http://127.0.0.1:{port}"
            async with client.get(root + "/streams") as response:
                assert response.status == 200
                assert await response.json() == {
                    "streams": {"high": "rtsp://camera/high", "low": "rtsp://camera/low"},
                    "recordingSession": session,
                    "timing": "ready",
                }
            async with client.post(root + "/detections", json={
                "recordingSession": session, "captureTimeUs": 123200, "frameReadNs": 77,
                "boxes": [{"type": "vehicle", "coord": [100, 100, 200, 200]}],
            }) as response:
                assert response.status == 200
                assert response.headers["X-Detection-Outcome"] == "matched_frame"
        assert camera.trigger_motion_start.await_args.args == (SmartDetectObjectType.VEHICLE,)
        assert camera.trigger_motion_start.await_args.kwargs["frame_wall_ms"] == 123456
        camera._make_external_crop.assert_awaited_once_with(
            9000, "vehicle", [100, 100, 200, 200], 77, 123456, camera._motion_event_id,
        )
        await camera.process_video_settings({
            "messageId": 1,
            "payload": {"video": {"video1": {"avSerializer": {"destinations": ["/dev/null"]}}}},
        })
        assert clock.session is None

        # Transcoded video keeps stock recording and still exposes the streams.
        authenticated = "rtsp://user:password@camera/high"
        camera.get_stream_source = AsyncMock(return_value=authenticated)
        camera.get_extra_ffmpeg_args = lambda _: "-c:v libx264"
        pipeline = await camera.video_command("video1", "example")
        assert pipeline.startswith("ffmpeg -nostdin -loglevel error")
        assert "--ffmpeg-command" not in pipeline
        assert "--detector-video-port" not in pipeline
        async with ClientSession() as client:
            async with client.get(root + "/streams") as response:
                assert await response.json() == {
                    "streams": {"high": authenticated, "low": authenticated},
                    "recordingSession": None,
                    "timing": "unavailable",
                }
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert camera.sink_runner is None
    assert camera._external_motion_watch is None
    assert camera._external_detection_watch is None


async def test_external_sidecar_enriches_a_camera_event_without_owning_it(camera, client):
    camera._init_detection_sink()
    camera.args.detector = "external"
    camera.args.detector_events = "enrich"
    camera.args.ai_classes = "vehicle,person"
    camera._motion_event_ts = None
    camera._motion_object_type = None
    camera._recording_clock = SimpleNamespace(match=AsyncMock(return_value=123456))
    camera.trigger_motion_start = AsyncMock()
    camera.trigger_motion_stop = AsyncMock()
    camera.trigger_motion_update = AsyncMock()
    boxes = [{"type": "vehicle", "coord": [120, 240, 310, 180]}]

    async with client.get("/state") as response:
        assert await response.json() == {"active": False}
    async with client.post("/detections", json={"boxes": boxes}) as response:
        assert response.status == 200
        assert response.headers["X-Detection-Outcome"] == "arrival_time"
    camera.trigger_motion_update.assert_not_awaited()

    camera._motion_event_ts = 1
    camera._motion_event_id = 1
    camera._motion_object_type = SmartDetectObjectType.PERSON
    async with client.get("/state") as response:
        assert await response.json() == {"active": True}
    async with client.post("/detections", json={
        "boxes": boxes, "recordingSession": "a" * 32, "captureTimeUs": 42,
    }) as response:
        assert response.headers["X-Detection-Outcome"] == "matched_frame"
    update = camera.trigger_motion_update.await_args
    assert update.kwargs["frame_wall_ms"] == 123456
    assert update.args[0][0]["objectType"] == "vehicle"
    async with client.post("/detections", json={"boxes": []}) as response:
        assert response.status == 200
    async with client.post("/motion", json={"zones": ["1"]}) as response:
        assert response.status == 200
    camera.trigger_motion_start.assert_not_awaited()
    camera.trigger_motion_stop.assert_not_awaited()
    camera.send.assert_not_awaited()


async def test_detector_owned_camera_events_ignore_native_start_and_stop(camera):
    camera.args.detector = "external"
    camera.args.detector_events = "detect"
    camera._motion_event_ts = None
    await camera.trigger_motion_start(SmartDetectObjectType.VEHICLE)
    assert camera._motion_event_ts is None
    camera._motion_event_ts = 42
    await camera.trigger_motion_stop()
    assert camera._motion_event_ts == 42
    camera.send.assert_not_awaited()
