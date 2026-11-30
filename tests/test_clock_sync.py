"""clock_sync trailers must carry evenly spaced, wall-clock-anchored times.

Protect uses the trailer after each FLV tag as that frame's timestamp. Arrival
time is bursty (ffmpeg hands tags over in batches), which gave audio frames
0 ms and 400 ms steps and broke browser live view.
"""

import io
import struct
import types

import pytest

from unifi import clock_sync
from unifi.clock_sync import TrailerClock

AUDIO_STEP = 0.032  # one AAC frame at 32 kHz


def burst_arrivals(count, step, batch, start=1.0):
    """(media, arrival) pairs where `batch` tags arrive at the same instant.

    A batch is released when its LAST tag is ready, like an encoder or a pipe
    that flushes several frames at once.
    """
    pairs = []
    for i in range(count):
        last_of_batch = (i // batch) * batch + batch - 1
        pairs.append((i * step, start + last_of_batch * step))
    return pairs


def test_burst_arrivals_keep_exact_media_spacing():
    clock = TrailerClock()
    pairs = burst_arrivals(400, AUDIO_STEP, batch=8)
    stamps = [clock.stamp(media, arrival) for media, arrival in pairs]

    arrival_steps = {round(b[1] - a[1], 6) for a, b in zip(pairs, pairs[1:])}
    assert arrival_steps == {0.0, round(8 * AUDIO_STEP, 6)}  # the broken input

    # Skip the first batch: the clock anchors on the first tag and settles on
    # the least-delayed tag at the end of that batch.
    steps = [b - a for a, b in zip(stamps[8:], stamps[9:])]
    assert all(abs(step - AUDIO_STEP) < 0.001 for step in steps)


def test_stamp_is_never_later_than_arrival():
    clock = TrailerClock()
    for media, arrival in burst_arrivals(400, AUDIO_STEP, batch=5):
        assert clock.stamp(media, arrival) <= arrival + 1e-9


def test_first_tag_is_stamped_with_its_arrival():
    assert TrailerClock().stamp(12.5, 0.25) == pytest.approx(0.25)


def test_slow_drift_is_followed_without_a_step():
    # Camera clock 200 ppm slow: every media second takes 1.0002 s to arrive.
    clock = TrailerClock()
    previous = None
    for i in range(int(3600 / AUDIO_STEP)):
        media = i * AUDIO_STEP
        arrival = 2.0 + media * 1.0002
        stamp = clock.stamp(media, arrival)
        assert arrival - stamp < 0.005  # stays tied to wall-clock
        if previous is not None:
            assert abs((stamp - previous) - AUDIO_STEP) < 0.0005
        previous = stamp


def test_fast_camera_clock_is_followed_too():
    clock = TrailerClock()
    for i in range(int(600 / AUDIO_STEP)):
        media = i * AUDIO_STEP
        arrival = 2.0 + media * 0.9998
        stamp = clock.stamp(media, arrival)
        assert 0 <= arrival - stamp < 0.005


def test_short_stall_does_not_move_the_timeline():
    clock = TrailerClock()
    before = clock.stamp(10.0, 11.0)
    # Next tag is 0.5 s late (network burst), below the re-anchor limit.
    late = clock.stamp(10.0 + AUDIO_STEP, 11.0 + AUDIO_STEP + 0.5)
    assert late - before == pytest.approx(AUDIO_STEP, abs=0.001)


def test_large_gap_reanchors_to_arrival():
    clock = TrailerClock()
    clock.stamp(10.0, 11.0)
    # Source stalled for 3 s but media time carried on: stay within Protect's
    # ~1 s tolerance by snapping to the arrival time.
    assert clock.stamp(10.0 + AUDIO_STEP, 14.0) == pytest.approx(14.0)


def test_timestamp_discontinuity_reanchors():
    clock = TrailerClock()
    clock.stamp(100.0, 101.0)
    # Media time restarts (new source / 32-bit wrap).
    assert clock.stamp(0.0, 101.05) == pytest.approx(101.05)
    assert clock.stamp(AUDIO_STEP, 101.05 + AUDIO_STEP) == pytest.approx(
        101.05 + AUDIO_STEP
    )


# --- end to end through main() -------------------------------------------


def flv_tag(tag_type, timestamp_ms, payload):
    size = len(payload)
    header = (
        bytes([tag_type])
        + size.to_bytes(3, "big")
        + (timestamp_ms & 0xFFFFFF).to_bytes(3, "big")
        + bytes([(timestamp_ms >> 24) & 0xFF])
        + b"\0\0\0"
    )
    return header + payload + (11 + size).to_bytes(4, "big")


def run_main(monkeypatch, tags, times):
    """Feed `tags` through clock_sync.main with time.time() returning `times`."""
    stream = b"FLV\x01\x05" + (9).to_bytes(4, "big") + (0).to_bytes(4, "big")
    stream += b"".join(tags)
    out = io.BytesIO()
    monkeypatch.setattr(
        clock_sync.sys, "stdin", types.SimpleNamespace(buffer=io.BytesIO(stream))
    )
    monkeypatch.setattr(clock_sync.sys, "stdout", types.SimpleNamespace(buffer=out))
    ticks = iter(times)
    monkeypatch.setattr(clock_sync.time, "time", lambda: next(ticks))
    clock_sync.main(types.SimpleNamespace(write_timestamps=True))
    return out.getvalue()


def read_trailers(output, tags):
    """Return (clock_rate, ticks) of the trailer that follows each tag."""
    pos = 13  # 9-byte FLV header + PreviousTagSize0
    trailers = []
    for tag in tags:
        assert output[pos : pos + len(tag)] == tag
        pos += len(tag)
        trailer = output[pos : pos + 16]
        pos += 16
        assert trailer[0] == 0
        trailers.append(
            (int.from_bytes(trailer[1:4], "big"), struct.unpack(">I", trailer[12:])[0])
        )
    assert pos == len(output)
    return trailers


def test_main_writes_media_spaced_trailers_for_bursts(monkeypatch):
    # Two batches of eight audio frames (32 ms apart in media time). Each batch
    # is handed over at one instant, when its last frame is ready.
    tags = [flv_tag(8, 1000 + i * 32, b"\xaf\x01" + bytes(20)) for i in range(16)]
    tags.append(flv_tag(9, 1512, b"\x17\x01" + bytes(50)))  # one video tag
    start = 1000.0
    elapsed = [2.0] * 8 + [2.256] * 8 + [2.288]
    out = run_main(monkeypatch, tags, [start, start] + [start + e for e in elapsed])

    trailers = read_trailers(out, tags)
    assert out[4] == 7  # custom FLV type bitmask is still written
    assert [rate for rate, _ in trailers] == [11025] * 16 + [90000]

    seconds = [ticks / rate for rate, ticks in trailers]
    # Nothing is stamped later than it arrived.
    assert all(stamp <= arrived + 1e-3 for stamp, arrived in zip(seconds, elapsed))
    # Once the clock has seen one whole batch, frames are spaced like the
    # media even though the second batch also arrived at a single instant.
    # (The old code gave all eight the same time, then jumped 256 ms.)
    steps = [b - a for a, b in zip(seconds[7:16], seconds[8:16])]
    assert len(steps) == 8
    assert all(abs(step - 0.032) < 0.001 for step in steps)
    # Video shares the audio timeline.
    assert seconds[16] - seconds[15] == pytest.approx(0.032, abs=0.001)


def test_main_still_injects_clock_sync_every_five_seconds(monkeypatch):
    tags = [flv_tag(8, 0, b"\xaf\x01"), flv_tag(8, 6000, b"\xaf\x01")]
    start = 50.0
    out = run_main(monkeypatch, tags, [start, start, start + 0.1, start + 6.1])
    assert out.count(b"onClockSync") == 1
    assert out.count(b"onMpma") == 1
