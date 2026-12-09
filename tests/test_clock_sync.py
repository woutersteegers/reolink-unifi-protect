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
    out = run_main(monkeypatch, tags, [start] + [start + e for e in elapsed])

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
    out = run_main(monkeypatch, tags, [start, start + 0.1, start + 6.1])
    assert out.count(b"onClockSync") == 1
    assert out.count(b"onMpma") == 1


# --- onClockSync marker ---------------------------------------------------


def amf_number(payload, key):
    """The AMF0 number stored under `key` in a script tag payload."""
    pos = payload.index(key.encode()) + len(key)
    assert payload[pos] == 0  # AMF0 number marker
    return struct.unpack(">d", payload[pos + 1 : pos + 9])[0]


def read_stream(output):
    """Every tag main() wrote, injected ones included, with its trailer.

    Returns dicts with `type`, `timestamp` (ms), `payload` and `seconds`
    (the trailer converted back to elapsed seconds).
    """
    pos = 13
    tags = []
    while pos < len(output):
        size = int.from_bytes(output[pos + 1 : pos + 4], "big")
        timestamp = int.from_bytes(
            output[pos + 7 : pos + 8] + output[pos + 4 : pos + 7], "big"
        )
        payload = output[pos + 11 : pos + 11 + size]
        pos += 11 + size + 4
        trailer = output[pos : pos + 16]
        pos += 16
        rate = int.from_bytes(trailer[1:4], "big")
        tags.append(
            {
                "type": output[pos - 16 - 4 - size - 11],
                "timestamp": timestamp,
                "payload": payload,
                "seconds": struct.unpack(">I", trailer[12:])[0] / rate,
            }
        )
    assert pos == len(output)
    return tags


def markers_with_their_tag(stream):
    """(onClockSync tag, the source tag it was injected in front of) pairs."""
    pairs = []
    for i, tag in enumerate(stream):
        if tag["type"] == 18 and b"onClockSync" in tag["payload"]:
            assert b"onMpma" in stream[i + 1]["payload"]
            pairs.append((tag, stream[i + 2]))
    return pairs


def audio_tags(count, step_ms=32):
    return [flv_tag(8, i * step_ms, b"\xaf\x01" + bytes(20)) for i in range(count)]


START = 1_700_000_000.0


def test_marker_wall_clock_matches_the_trailer_of_its_tag(monkeypatch):
    # 20 s of audio delivered in batches of eight frames.
    tags = audio_tags(625)
    arrivals = [arrival for _, arrival in burst_arrivals(625, AUDIO_STEP, batch=8)]
    out = run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])

    pairs = markers_with_their_tag(read_stream(out))
    assert len(pairs) == 3
    for marker, tag in pairs:
        assert amf_number(marker["payload"], "streamClock") == tag["timestamp"]
        wall = amf_number(marker["payload"], "wallClock") / 1000
        # Same instant as the trailer Protect stores for that frame (trailers
        # are whole ticks of an 11025 Hz clock, hence the tolerance).
        assert wall - START == pytest.approx(tag["seconds"], abs=0.0002)


def test_marker_mapping_does_not_move_with_bursts(monkeypatch):
    # Batches of seven: 5 s of media never ends on a batch boundary, so each
    # marker sits at a different position inside its burst. With arrival time
    # as the wall-clock the mapping moved by up to a whole burst (224 ms).
    tags = audio_tags(1250)
    arrivals = [arrival for _, arrival in burst_arrivals(1250, AUDIO_STEP, batch=7)]
    out = run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])

    pairs = markers_with_their_tag(read_stream(out))
    assert len(pairs) == 7
    offsets = [
        amf_number(m["payload"], "wallClock") - amf_number(m["payload"], "streamClock")
        for m, _ in pairs
    ]
    assert max(offsets) - min(offsets) < 1.0  # milliseconds


def test_marker_cadence_follows_media_time_not_arrival(monkeypatch):
    # 12 s of media arriving in 3 s of wall-clock (a backlog being flushed):
    # the wall-clock timer would have sent no marker at all.
    tags = audio_tags(375)
    arrivals = [1.0 + i * 0.008 for i in range(375)]
    out = run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])

    pairs = markers_with_their_tag(read_stream(out))
    assert [tag["timestamp"] for _, tag in pairs] == [5024, 10048]


def test_marker_follows_camera_clock_drift(monkeypatch):
    # Ten minutes from a camera whose clock runs 200 ppm slow. A wall-clock
    # fixed at stream start would be 120 ms behind by the end.
    count = int(600 / AUDIO_STEP)
    tags = audio_tags(count)
    arrivals = [2.0 + i * AUDIO_STEP * 1.0002 for i in range(count)]
    out = run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])

    pairs = markers_with_their_tag(read_stream(out))
    assert len(pairs) == 119
    for marker, tag in pairs:
        arrived = START + 2.0 + tag["timestamp"] / 1000 * 1.0002
        wall = amf_number(marker["payload"], "wallClock") / 1000
        assert -1e-6 <= arrived - wall < 0.005  # float rounding at 1.7e9


def test_stall_sends_a_marker_with_the_new_mapping_at_once(monkeypatch):
    # The source stalls for 3 s after 2 s of media, then carries on.
    tags = audio_tags(100)
    arrivals = [1.0 + i * AUDIO_STEP + (3.0 if i >= 63 else 0.0) for i in range(100)]
    out = run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])

    pairs = markers_with_their_tag(read_stream(out))
    # Not due on cadence yet (3.2 s of media), sent because the clock jumped.
    assert [tag["timestamp"] for _, tag in pairs] == [63 * 32]
    marker, tag = pairs[0]
    wall = amf_number(marker["payload"], "wallClock") / 1000
    assert wall == pytest.approx(START + arrivals[63], abs=0.0002)
    assert wall - START == pytest.approx(tag["seconds"], abs=0.0002)


def test_short_stall_sends_no_extra_marker(monkeypatch):
    tags = audio_tags(100)
    arrivals = [1.0 + i * AUDIO_STEP + (0.5 if i >= 63 else 0.0) for i in range(100)]
    out = run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])
    assert markers_with_their_tag(read_stream(out)) == []


def test_timestamp_restart_sends_a_marker_at_once(monkeypatch):
    tags = [flv_tag(8, 100_000 + i * 32, b"\xaf\x01") for i in range(10)]
    tags += [flv_tag(8, i * 32, b"\xaf\x01") for i in range(10)]
    arrivals = [1.0 + i * AUDIO_STEP for i in range(20)]
    out = run_main(monkeypatch, tags, [START] + [START + a for a in arrivals])

    pairs = markers_with_their_tag(read_stream(out))
    assert [tag["timestamp"] for _, tag in pairs] == [0]
    marker, _ = pairs[0]
    wall = amf_number(marker["payload"], "wallClock") / 1000
    assert wall == pytest.approx(START + arrivals[10], abs=0.0002)


def test_source_clock_survives_a_relay_timestamp_reset(monkeypatch):
    def capture(locally_zeroed_at):
        absolute_base = START * 1000 + locally_zeroed_at
        metadata = clock_sync.FLVObject()
        metadata["streamName"] = "garage-fixture"
        frames = [clock_sync.create_script_tag("onMetaData", metadata, 0)]
        frames += [
            flv_tag(9, pts - locally_zeroed_at, b"\x17\x01" + bytes(8))
            for pts in (3000, 4000)
        ]
        source = io.BytesIO(
            b"FLV\x01\x05\x00\x00\x00\x09" + bytes(4) + b"".join(frames)
        )
        output = io.BytesIO()
        monkeypatch.setattr(clock_sync, "write", output.write)

        class Timing:
            @property
            def source_base_ms(self):
                # Protect can associate the socket with its ingest point even
                # before timing is ready and the relay can emit video frames.
                [first] = read_stream(output.getvalue())
                assert first["payload"].startswith(b"\x02\x00\x0aonMetaData")
                assert b"garage-fixture" in first["payload"]
                return int(absolute_base)

        clock_sync.stream(source=source, capture_timing=Timing())
        tags = read_stream(output.getvalue())
        assert [tag["type"] for tag in tags] == [18, 18, 18, 9, 9]
        marker = tags[1]
        assert b"onClockSync" in marker["payload"]
        anchor = amf_number(marker["payload"], "wallClock") - amf_number(
            marker["payload"], "streamClock"
        )
        return [anchor + t["seconds"] * 1000 for t in tags if t["type"] == 9]

    assert capture(0) == capture(3000) == [START * 1000 + 3000, START * 1000 + 4000]
