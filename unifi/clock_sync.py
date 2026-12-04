"""
Helper program to inject absolute wall clock time into FLV stream for recordings

Every tag is followed by a trailer that tells Protect when the tag happened.
Protect uses that value as the frame's timestamp, so it must be evenly spaced
like the media itself AND stay close to real elapsed wall-clock time. See
TrailerClock for how both are met.
"""

import argparse
import socket
import struct
import sys
import time

from flvlib3.astypes import FLVObject
from flvlib3.primitives import make_ui8, make_ui32
from flvlib3.tags import create_script_tag

from unifi.frame_clock import FrameClockPublisher


def read_bytes(source, num_bytes):
    read_bytes = 0
    buf = b""
    while read_bytes < num_bytes:
        d_in = source.read(num_bytes - read_bytes)
        if d_in:
            read_bytes += len(d_in)
            buf += d_in
        else:
            return buf
    return buf


def write(data):
    sys.stdout.buffer.write(data)


def write_log(data):
    sys.stderr.buffer.write(f"{data}\n".encode())


class TrailerClock:
    """Media timestamps anchored to elapsed wall-clock time.

    Stamping each tag with the moment it passes through this process (its
    ARRIVAL time) is wrong: ffmpeg hands tags over in bursts, so the tags of
    one burst all get the same time and the next burst is far ahead. Protect
    stores those values as frame timestamps: on a real stream, 39% of audio
    frames had a 0 ms step and others up to 438 ms where 32 ms is correct.
    Native apps tolerate that; browser (MSE) live view sees overlapping and
    missing audio, starves its audio buffer and seeks forever.

    So the trailer carries the tag's own media time plus an offset that ties
    it to elapsed wall-clock time:

    - the offset follows the SMALLEST (arrival - media) seen, i.e. the tags
      that were delayed least. A trailer is therefore never later than the
      tag's real arrival, and Protect never sees a frame "from the future";
    - when arrival runs ahead of media time the offset only creeps up, at
      MAX_SLEW seconds per second of media. That follows camera clock drift
      and ignores bursts;
    - if the two clocks end up more than REANCHOR apart (stalled source,
      timestamp discontinuity or wrap) the offset is reset, well before
      Protect's own ~1000 ms limit at which it drops frames.

    One offset serves audio and video, so their sync stays as ffmpeg made it.
    The onClockSync marker takes its wall-clock from the same value, so the
    marker and the trailers around it always describe one timeline.

    `reanchored` is True after a stamp() that reset the offset by more than
    REANCHOR: the stream-to-wall-clock mapping just jumped.
    """

    MAX_SLEW = 0.001
    REANCHOR = 0.8

    def __init__(self):
        self._offset = None
        self._last_media = 0.0
        self.reanchored = False

    def stamp(self, media_seconds, arrival_elapsed):
        error = arrival_elapsed - media_seconds
        self.reanchored = (
            self._offset is not None and abs(error - self._offset) > self.REANCHOR
        )
        if (
            self._offset is None
            or error < self._offset
            or error - self._offset > self.REANCHOR
        ):
            self._offset = error
        else:
            advanced = max(0.0, media_seconds - self._last_media)
            self._offset += min(error - self._offset, self.MAX_SLEW * advanced)
        self._last_media = media_seconds
        return max(0.0, media_seconds + self._offset)


SYNC_INTERVAL_MS = 5000


def write_timestamp_trailer(is_packet, ts):
    # 16-byte inter-tag trailer: one zero byte, a 3-byte clock rate
    # (90000 for video tags, 11025 for everything else), 8 padding bytes,
    # then elapsed wall-clock in TICKS OF THAT CLOCK (as produced by
    # TrailerClock: evenly spaced media time, anchored to wall-clock).
    # The old fixed
    # ts*100000 made Protect's ms derive audio wall-clocks running 9x
    # fast and video 1.11x fast; once the drift crossed its 1000 ms
    # threshold it dropped frames (InNetLiveFLVStream::FeedData FAILED),
    # starving live view and the recorder.
    write(make_ui8(0))
    if is_packet:
        clock = 90000
        write(bytes([1, 95, 144, 0, 0, 0, 0, 0, 0, 0, 0]))
    else:
        clock = 11025
        write(bytes([0, 43, 17, 0, 0, 0, 0, 0, 0, 0, 0]))

    write(make_ui32(int(ts * clock) & 0xFFFFFFFF))


def main(args):
    frame_clock = getattr(args, "frame_clock", None)
    if frame_clock is None:
        stream()
        return
    port, session = frame_clock
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
        sender.setblocking(False)
        stream(FrameClockPublisher(sender, int(port), bytes.fromhex(session)))


def stream(publisher=None):
    source = sys.stdin.buffer

    header = read_bytes(source, 3)

    if header != b"FLV":
        print("Not a valid FLV file")
        return
    write(header)

    # Skip rest of FLV header
    write(read_bytes(source, 1))
    read_bytes(source, 1)
    # Write custom bitmask for FLV type
    write(make_ui8(7))
    write(read_bytes(source, 4))

    # Tag 0 previous size
    write(read_bytes(source, 4))

    start = time.time()
    clock = TrailerClock()
    # Media timestamp (ms) of the tag the last onClockSync went out with.
    last_sync = None
    i = 0
    while True:
        # Packet structure from Wikipedia:
        #
        # Size of previous packet	uint32_be	0	For first packet set to NULL
        #
        # Packet Type	uint8	18	For first packet set to AMF Metadata
        # Payload Size	uint24_be	varies	Size of packet data only
        # Timestamp Lower	uint24_be	0	For first packet set to NULL
        # Timestamp Upper	uint8	0	Extension to create a uint32_be value
        # Stream ID	uint24_be	0	For first stream of same type set to NULL
        #
        # Payload Data	freeform	varies	Data as defined by packet type

        header = read_bytes(source, 12)
        if len(header) != 12:
            write(header)
            return

        # Packet type
        packet_type = header[0]

        # Get payload size to know how many bytes to read
        high, low = struct.unpack(">BH", header[1:4])
        payload_size = (high << 16) + low

        # Get timestamp to inject into clock sync tag
        low_high = header[4:8]
        combined = bytes([low_high[3]]) + low_high[:3]
        timestamp = struct.unpack(">i", combined)[0]

        now = time.time()
        trailer_ts = clock.stamp(timestamp / 1000.0, now - start)
        if last_sync is None:
            last_sync = timestamp
        # Every SYNC_INTERVAL_MS of MEDIA time (arrival is bursty, so counting
        # wall-clock seconds made the marker land on a different frame each
        # time), and at once when the mapping jumps: the timestamps restart
        # or the trailer clock re-anchors after a stall.
        if abs(timestamp - last_sync) >= SYNC_INTERVAL_MS or clock.reanchored:
            last_sync = timestamp
            # Insert a custom packet every so often for time synchronization
            data = FLVObject()
            data["streamClock"] = int(timestamp)
            data["streamClockBase"] = 0
            # The wall-clock of THIS tag on the trailer timeline, not the
            # moment it arrived: with arrival time, a marker inside a burst
            # disagreed with the trailers by up to the length of the burst.
            data["wallClock"] = (start + trailer_ts) * 1000
            if publisher is not None:
                publisher.anchor(timestamp, data["wallClock"])
            packet_to_inject = create_script_tag("onClockSync", data, timestamp)
            write(packet_to_inject)

            # Write 15 byte trailer
            write_timestamp_trailer(False, trailer_ts)

            # Write mpma tag
            # {'cs': {'cur': 1500000.0,
            #         'max': 1500000.0,
            #         'min': 32000.0},
            #  'm': {'cur': 750000.0,
            #        'max': 1500000.0,
            #        'min': 750000.0},
            #  'r': 0.0,
            #  'sp': {'cur': 1500000.0,
            #         'max': 1500000.0,
            #         'min': 150000.0},
            #  't': 750000.0}

            data = FLVObject()
            data["cs"] = FLVObject()
            data["cs"]["cur"] = 1500000
            data["cs"]["max"] = 1500000
            data["cs"]["min"] = 1500000

            data["m"] = FLVObject()
            data["m"]["cur"] = 1500000
            data["m"]["max"] = 1500000
            data["m"]["min"] = 1500000
            data["r"] = 0

            data["sp"] = FLVObject()
            data["sp"]["cur"] = 1500000
            data["sp"]["max"] = 1500000
            data["sp"]["min"] = 1500000
            data["t"] = 75000.0
            packet_to_inject = create_script_tag("onMpma", data, 0)

            write(packet_to_inject)

            # Write 15 byte trailer
            write_timestamp_trailer(False, trailer_ts)

        payload = read_bytes(source, payload_size)
        if publisher is not None and packet_type == 9 and payload_size and len(payload) == payload_size:
            # The 12-byte read includes one payload byte after the 11-byte FLV tag header.
            publisher.publish(header[-1:] + payload[:-1], trailer_ts * 1000)
        write(header)
        write(payload)

        # Write previous packet size
        write(read_bytes(source, 3))

        # Write 15 byte trailer
        write_timestamp_trailer(packet_type == 9, trailer_ts)

        # Write mpma tag
        i += 1


def parse_args():
    parser = argparse.ArgumentParser(description="Modify Protect FLV stream")
    parser.add_argument(
        "--write-timestamps",
        action="store_true",
        help="Indicates we should write timestamp in between packets",
    )
    parser.add_argument("--frame-clock", nargs=2, metavar=("PORT", "SESSION"))
    return parser.parse_args()


if __name__ == "__main__":
    main(parse_args())
