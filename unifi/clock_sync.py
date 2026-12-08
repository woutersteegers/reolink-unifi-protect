"""
Helper program to inject absolute wall clock time into FLV stream for recordings

Every tag is followed by a trailer that tells Protect when the tag happened.
Protect uses that value as the frame's timestamp, so it must be evenly spaced
like the media itself AND stay close to real elapsed wall-clock time. See
TrailerClock for how both are met.
"""

import argparse
import os
import secrets
import shlex
import socket
import struct
import subprocess
import sys
import time
from collections import OrderedDict
from contextlib import ExitStack, suppress
from fractions import Fraction
from threading import Lock, Thread

from flvlib3.astypes import FLVObject
from flvlib3.primitives import make_ui8, make_ui32
from flvlib3.tags import create_script_tag

FRAME = struct.Struct("!16sqq")
MAX_MATCH_ERROR_US = 1000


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
    if getattr(args, "recording_timing_port", None) is None:
        stream()
        return
    address = ("127.0.0.1", args.recording_timing_port)
    session = secrets.token_bytes(16)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as timing:
        timing.setblocking(False)

        def publish(capture_us, wall_ms):
            with suppress(OSError):
                timing.sendto(FRAME.pack(session, capture_us, wall_ms), address)

        record_with_timing(shlex.split(args.ffmpeg_command), args.video_codec, publish)


def stream(publish=None, *, source=None):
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
    anchor_ms = None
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
            anchor_ms = data["wallClock"] - timestamp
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
        write(header)
        write(payload)

        # Write previous packet size
        write(read_bytes(source, 3))

        # Write 15 byte trailer
        write_timestamp_trailer(packet_type == 9, trailer_ts)
        if (
            publish is not None
            and anchor_ms is not None
            and packet_type == 9
            and len(payload) == payload_size
            and len(payload) >= 6
            and (header[-1] & 15) in (7, 8)
            and payload[0] == 1
            and header[-1] >> 4 != 6
        ):
            composition_ms = int.from_bytes(payload[1:4], "big", signed=True)
            publish(
                timestamp + composition_ms,
                round(anchor_ms + trailer_ts * 1000 + composition_ms),
            )

        # Write mpma tag
        i += 1


def packet_references(stream):
    """Read millisecond presentation times that have genuine packet side data."""
    scale = None
    for line in stream:
        if line.startswith(b"#tb 0:"):
            scale = Fraction(line.split()[-1].decode()) * 1000
        elif scale is not None and b", Producer Reference Time," in line:
            _, _, pts, _ = line.split(b",", 3)
            ticks = int(pts) * scale
            yield int(ticks + (0.5 if ticks >= 0 else -0.5)), True


def producer_times(stream):
    """Read the capture clock carried in video-only MP4 reference-time boxes."""
    previous_offset = None
    while len(header := stream.read(8)) == 8:
        size, kind = struct.unpack(">I4s", header)
        if size < 8:
            return
        data = stream.read(size - 8)
        if kind != b"prft" or len(data) != 24 or data[0] != 1:
            continue
        _, _, ntp, pts = struct.unpack(">IIQq", data)
        capture_us = (((ntp * 1000 + (1 << 31)) >> 32) - 2_208_988_800_000) * 1000
        offset = capture_us - pts * 1000
        # The first reference after a sender report can be associated with a
        # neighboring frame by libavformat. Confirm the offset on successive packets.
        if (
            capture_us > 0
            and previous_offset is not None
            and abs(offset - previous_offset) <= MAX_MATCH_ERROR_US
        ):
            yield pts, capture_us
        previous_offset = offset


class FrameTiming:
    """Pair the two FFmpeg timing outputs with the frame clock_sync wrote."""

    def __init__(self, publish):
        self.publish = publish
        self.pending = OrderedDict()
        self.lock = Lock()

    def add(self, pts, field, value):
        with self.lock:
            frame = self.pending.setdefault(pts, {})
            frame[field] = value
            if len(frame) == 3:
                self.publish(frame["capture"], frame["wall"])
                del self.pending[pts]
            elif len(self.pending) > 256:
                self.pending.popitem(last=False)

    def read(self, source, parser, field):
        with source:
            for pts, value in parser(source):
                self.add(pts, field, value)


def stop_process(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def record_with_timing(command, codec, publish):
    """Run FFmpeg once, using its tee muxer to expose genuine RTCP frame times."""
    timing = FrameTiming(publish)
    aud = 35 if codec == "hevc" else 9
    # Only access-unit delimiters go to the timing muxers. The FLV keeps
    # the original encoded video, audio and recording options.
    timing_output = (
        f"onfail=ignore:select=v:flush_packets=1:"
        f"bsfs/v={codec}_metadata=aud=insert,filter_units=pass_types={aud}"
    )
    with ExitStack() as stack:
        crc_in, crc_out = (
            stack.enter_context(os.fdopen(fd, mode))
            for fd, mode in zip(os.pipe(), ("rb", "wb"))
        )
        mp4_in, mp4_out = (
            stack.enter_context(os.fdopen(fd, mode))
            for fd, mode in zip(os.pipe(), ("rb", "wb"))
        )
        tee = (
            "[f=flv:flush_packets=1]pipe:1"
            f"|[f=framecrc:{timing_output}]pipe:{crc_out.fileno()}"
            f"|[f=mp4:{timing_output}:movflags=+empty_moov+default_base_moof+frag_every_frame:"
            f"write_prft=wallclock:video_track_timescale=1000]pipe:{mp4_out.fileno()}"
        )
        mapping = [] if "-map" in command else ["-map", "0:v:0", "-map", "0:a:0?"]
        ffmpeg = subprocess.Popen(
            [
                *command,
                *mapping,
                "-copyts",
                "-avoid_negative_ts",
                "disabled",
                "-f",
                "tee",
                tee,
            ],
            stdout=subprocess.PIPE,
            pass_fds=(crc_out.fileno(), mp4_out.fileno()),
        )
        stack.enter_context(ffmpeg)
        stack.callback(stop_process, ffmpeg)
        crc_out.close()
        mp4_out.close()

        for source, parser, field in (
            (crc_in, packet_references, "reference"),
            (mp4_in, producer_times, "capture"),
        ):
            Thread(
                target=timing.read, args=(source, parser, field), daemon=True
            ).start()

        flv = ffmpeg.stdout
        if codec == "hevc":
            converter = stack.enter_context(
                subprocess.Popen(
                    [sys.executable, "-m", "unifi.hevc_flv"],
                    stdin=flv,
                    stdout=subprocess.PIPE,
                )
            )
            stack.callback(stop_process, converter)
            flv.close()
            flv = converter.stdout
        stream(lambda pts, wall: timing.add(pts, "wall", wall), source=flv)


def parse_args():
    parser = argparse.ArgumentParser(description="Modify Protect FLV stream")
    parser.add_argument(
        "--write-timestamps",
        action="store_true",
        help="Indicates we should write timestamp in between packets",
    )
    parser.add_argument("--recording-timing-port", type=int)
    parser.add_argument("--ffmpeg-command")
    parser.add_argument("--video-codec", choices=("h264", "hevc"))
    args = parser.parse_args()
    if args.recording_timing_port is not None and not (
        args.ffmpeg_command and args.video_codec
    ):
        parser.error("recording timing requires --ffmpeg-command and --video-codec")
    return args


if __name__ == "__main__":
    main(parse_args())
