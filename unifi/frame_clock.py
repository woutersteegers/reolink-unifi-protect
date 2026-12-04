"""Match external detection pictures to the primary recording clock."""

import asyncio
import hashlib
from collections import OrderedDict
import secrets
import struct

FRAME_NOTICE = struct.Struct("!16s32sq")
CACHE_SIZE = 256
MAX_AGE = 3
MATCH_TIMEOUT = 0.75
MAX_PENDING = 32


def picture_key(payload):
    """Hash the VCL NAL units of a four-byte-length-prefixed AVC picture."""
    digest = hashlib.sha256()
    found = False
    while len(payload) >= 4:
        size = int.from_bytes(payload[:4], "big")
        if not size or size > len(payload) - 4:
            return None
        unit, payload = payload[4:4 + size], payload[4 + size:]
        if unit[0] & 31 in (1, 5):
            unit = unit.rstrip(b"\0")
            digest.update(len(unit).to_bytes(4, "big"))
            digest.update(unit)
            found = True
    return digest.digest() if found and not payload else None


class FrameClockPublisher:
    def __init__(self, sender, port, session):
        self.sender = sender
        self.address = ("127.0.0.1", port)
        self.session = session
        self.anchor_ms = None

    def anchor(self, stream_ms, wall_ms):
        self.anchor_ms = wall_ms - stream_ms

    def publish(self, payload, trailer_ms):
        if self.anchor_ms is None or len(payload) < 5 or payload[0] & 15 != 7 or payload[1] != 1:
            return
        key = picture_key(payload[5:])
        if key is None:
            return
        composition_ms = int.from_bytes(payload[2:5], "big", signed=True)
        stamp = round(self.anchor_ms + trailer_ms + composition_ms)
        try:
            self.sender.sendto(FRAME_NOTICE.pack(self.session, key, stamp), self.address)
        except OSError:
            # A detector must not back up the recording.
            pass


class RecordingClock(asyncio.DatagramProtocol):
    def __init__(self):
        self.transport = None
        self.session = None
        self.frames = OrderedDict()
        self.pending = {}
        self.last_stamp = 0
        self.received = self.matched = self.unmatched = 0

    def connection_made(self, transport):
        self.transport = transport

    def reset(self, session=None):
        self.session = session
        self.frames.clear()
        for waiter in self.pending.values():
            if not waiter.done():
                waiter.set_result(None)
        self.pending.clear()

    def new_recording(self):
        self.reset(secrets.token_bytes(16))
        port = self.transport.get_extra_info("sockname")[1]
        return port, self.session.hex()

    def datagram_received(self, data, address):
        if len(data) != FRAME_NOTICE.size:
            return
        session, key, stamp = FRAME_NOTICE.unpack(data)
        if session != self.session or stamp <= 0:
            return
        self.received += 1
        self.frames[key] = (stamp, asyncio.get_running_loop().time())
        self.frames.move_to_end(key)
        if len(self.frames) > CACHE_SIZE:
            self.frames.popitem(last=False)
        waiter = self.pending.get(key)
        if waiter is not None and not waiter.done():
            waiter.set_result(stamp)

    async def resolve(self, key):
        loop = asyncio.get_running_loop()
        cached = self.frames.get(key)
        stamp = None
        if cached is not None and loop.time() - cached[1] <= MAX_AGE:
            stamp = cached[0]
        elif self.session is not None and key not in self.pending and len(self.pending) < MAX_PENDING:
            session = self.session
            waiter = loop.create_future()
            self.pending[key] = waiter
            try:
                stamp = await asyncio.wait_for(waiter, timeout=MATCH_TIMEOUT)
                if self.session != session:
                    stamp = None
            except TimeoutError:
                pass
            finally:
                if self.pending.get(key) is waiter:
                    del self.pending[key]
        if stamp is None or stamp <= self.last_stamp:
            self.unmatched += 1
            return None
        self.last_stamp = stamp
        self.matched += 1
        return stamp

    def stats(self):
        return {"received": self.received, "matched": self.matched, "unmatched": self.unmatched}

    def close(self):
        self.reset()
        self.transport.close()
