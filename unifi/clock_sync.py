"""
Helper program to inject absolute wall clock time into FLV stream for recordings

Every tag is followed by a trailer that tells Protect when the tag happened.
Protect uses that value as the frame's timestamp, so it must be evenly spaced
like the media itself AND stay close to real elapsed wall-clock time. See
TrailerClock for how both are met.
"""

import argparse
import struct
import sys
import time
from itertools import chain

from flvlib3.astypes import FLVObject
from flvlib3.primitives import make_ui8, make_ui32
from flvlib3.tags import create_script_tag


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
    stream()


def flv_tags(source):
    while len(header := read_bytes(source, 12)) == 12:
        arrived = time.time()
        payload_size = int.from_bytes(header[1:4], "big")
        timestamp = struct.unpack(">i", header[7:8] + header[4:7])[0]
        payload = read_bytes(source, payload_size)
        previous_size = read_bytes(source, 3)
        yield header, payload, previous_size, timestamp, arrived


def source_clock_tags(tags, timing):
    # Read FLV while the tee timing pipes fill. Waiting on timing without
    # reading FLV can block FFmpeg on its first large keyframe.
    queued = []
    size = 0
    for tag in tags:
        queued.append(tag)
        size += len(tag[0]) + len(tag[1]) + len(tag[2])
        if (base := timing.source_base_ms) is not None:
            earliest = min(0, *(item[3] for item in queued))
            return chain(queued, tags), base, earliest
        if len(queued) >= 240 or size > 16 * 1024 * 1024:
            break
    raise OSError("Protect relay received no verified source clock")


def stream(*, source=None, capture_timing=None):
    if source is None:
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
    tags = flv_tags(source)
    if capture_timing is not None:
        metadata = next(tags, None)
        if metadata is None:
            return
        header, payload, previous_size, _, _ = metadata
        # Protect looks up the ingest point using streamName in the first tag.
        # Send the FFmpeg metadata before waiting for the shared capture clock.
        if header[0] != 18 or not (header[-1:] + payload).startswith(
            b"\x02\x00\x0aonMetaData"
        ):
            raise OSError("Protect relay must start with an onMetaData tag")
        write(header + payload + previous_size)
        write_timestamp_trailer(False, 0)
        tags, source_base, media_origin = source_clock_tags(tags, capture_timing)
    for header, payload, previous_size, timestamp, arrived in tags:
        packet_type = header[0]
        if capture_timing is not None:
            trailer_ts = (timestamp - media_origin) / 1000
        else:
            trailer_ts = clock.stamp(timestamp / 1000.0, arrived - start)
            if last_sync is None:
                last_sync = timestamp
        # Every SYNC_INTERVAL_MS of MEDIA time (arrival is bursty, so counting
        # wall-clock seconds made the marker land on a different frame each
        # time), and at once when the mapping jumps: the timestamps restart
        # or the trailer clock re-anchors after a stall.
        if (
            last_sync is None
            or abs(timestamp - last_sync) >= SYNC_INTERVAL_MS
            or clock.reanchored
        ):
            last_sync = timestamp
            # Insert a custom packet every so often for time synchronization
            data = FLVObject()
            data["streamClock"] = int(timestamp)
            data["streamClockBase"] = 0
            # The wall-clock of THIS tag on the trailer timeline, not the
            # moment it arrived: with arrival time, a marker inside a burst
            # disagreed with the trailers by up to the length of the burst.
            if capture_timing is not None:
                # Protect subtracts the marker's stream clock, then adds the
                # relative time in each trailer. Together they reconstruct
                # the Eufy input's absolute capture time for this tag.
                data["streamClock"] = timestamp - media_origin
                data["wallClock"] = source_base + timestamp
            else:
                data["wallClock"] = (start + trailer_ts) * 1000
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

        write(header)
        write(payload)
        write(previous_size)
        write_timestamp_trailer(packet_type == 9, trailer_ts)


def parse_args():
    parser = argparse.ArgumentParser(description="Modify Protect FLV stream")
    parser.add_argument(
        "--write-timestamps",
        action="store_true",
        help="Indicates we should write timestamp in between packets",
    )
    return parser.parse_args()


if __name__ == "__main__":
    main(parse_args())
