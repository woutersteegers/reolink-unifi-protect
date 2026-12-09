"""Relay Eufy recordings using the RTCP clock shared by all input profiles."""

import argparse
import os
import shlex
import struct
import subprocess
import sys
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from fractions import Fraction
from threading import Lock, Thread

MAX_MATCH_ERROR_US = 1000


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


class SourceTiming:
    """Match FFmpeg sender-report time to the packet presentation time."""

    def __init__(self):
        self.pending = OrderedDict()
        self.lock = Lock()
        self.source_base_ms = None

    def add(self, pts, field, value):
        with self.lock:
            frame = self.pending.setdefault(pts, {})
            frame[field] = value
            if (
                self.source_base_ms is None
                and "reference" in frame
                and "capture" in frame
            ):
                self.source_base_ms = frame["capture"] // 1000 - pts
            if "reference" in frame and "capture" in frame:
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


@contextmanager
def relay_stream(command, codec, timing):
    """Run FFmpeg once, using its tee muxer to expose genuine RTCP frame times."""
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
        yield flv


def main():
    from unifi.clock_sync import stream

    parser = argparse.ArgumentParser(
        description="Relay a source-clocked Eufy recording"
    )
    parser.add_argument("--ffmpeg-command", required=True)
    parser.add_argument("--video-codec", choices=("h264", "hevc"), required=True)
    args = parser.parse_args()
    timing = SourceTiming()
    with relay_stream(
        shlex.split(args.ffmpeg_command), args.video_codec, timing
    ) as flv:
        stream(source=flv, capture_timing=timing)


if __name__ == "__main__":
    main()
