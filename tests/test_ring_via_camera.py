import argparse
import logging

from unifi.cams.rtsp import RTSPCam


async def test_ring_via_camera_sends_the_mcu_event():
    cam = RTSPCam.__new__(RTSPCam)
    cam.args = argparse.Namespace(
        host="nvr",
        mac="02:0D:0E:52:84:2B",
        ring_via_camera=True,
        protect_ring_user=None,
        protect_ring_password=None,
    )
    cam.logger = logging.getLogger("test")
    cam._msg_id = 0
    sent = []

    async def send(msg):
        sent.append(msg)

    cam.send = send
    await cam.trigger_ring()
    await cam.trigger_ring()  # inside the 10 s window
    assert len(sent) == 1
    assert sent[0]["functionName"] == "MCUEventMessage"
    assert sent[0]["payload"] == {"eventType": "EventRingButtonPressed"}
    assert sent[0]["timeStamp"].endswith("Z")


async def test_no_route_configured_does_not_ring():
    cam = RTSPCam.__new__(RTSPCam)
    cam.args = argparse.Namespace(
        host="nvr", mac="02:0D:0E:52:84:2B", protect_ring_user=None, protect_ring_password=None
    )
    cam.logger = logging.getLogger("test")

    async def send(msg):
        raise AssertionError("must not ring")

    cam.send = send
    await cam.trigger_ring()
