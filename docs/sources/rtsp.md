---
sidebar_position: 1
---

# RTSP

Most generic cameras are supported via the RTSP integration.
Depending on your camera, you might need specific flags to make live-streaming smoother.
Check for your specific camera model in the docs before trying this.

```sh
unifi-cam-proxy -H {NVR IP} -i {Camera IP} -c /client.pem -t {Adoption token} \
  rtsp \
  -s {rtsp stream}
```

## Hardware Acceleration

```sg
unifi-cam-proxy -H {NVR IP} -i {Camera IP} -c /client.pem -t {Adoption token} \
  rtsp \
  -s {rtsp stream} \
  --ffmpeg-args='-hwaccel vaapi -hwaccel_device /dev/dri/renderD128 -hwaccel_output_format yuv420p'
```

## Bind the HTTP listeners

Use `--http-bind-address 127.0.0.1` with `--http-api` or
`--ai-sink-port` when the caller runs on the same host. These endpoints
do not authenticate callers. A bundled sidecar's detection input remains
loopback-only.

## External detector capabilities

With `--external-detector` and `--detector-capabilities-port PORT`, the proxy
reads `GET http://127.0.0.1:PORT/capabilities` before it advertises features
to Protect. The detector should serve it before opening the recording feed:

```json
{"motion": true, "objectTypes": ["person", "vehicle", "animal"], "audioTypes": []}
```

Use an empty `objectTypes` array when there is no object detection. The
external reporting API currently carries motion and object boxes, so it does
not advertise audio detections. If the endpoint is unavailable, times out,
or returns an invalid response, the proxy keeps its default capabilities.

## Sidecar selection

All camera inputs accept `--detector external --ai-sink-port PORT` for an
independently managed detector. A camera configuration with a bundled provider
can use `--detector builtin`. The bundled Reolink provider is available on an
RTSP input configured with `--reolink-ai-host` and its camera credentials.

Use `--detector-events detect` to give the detector ownership of events, or
`--detector-events enrich` to add boxes to existing camera smart events.
External sidecars default to detect. The bundled Reolink sidecar defaults to
enrich and uses `GET /state` to turn its feed on when the camera signals activity.
Both selections expose the detector API on loopback.

The legacy `--ai-sidecar` and `--external-detector` options remain available
and retain their existing native event routing when no ownership mode is set.
The Reolink `--ai-sidecar-always-on` option remains the default override for its
bundled detector.

## Detection reports

The bundled Reolink sidecar and external detectors both send
`POST /detections` with a JSON object containing a `boxes` array. Each box
has a `type`, a `confidence` from 0 to 1, and `coord` as
`[left, top, width, height]` in normalized 0–1000 image coordinates.
The selected provider determines whether exact frame timing is available.

### Reolink sidecar timing

The bundled sidecar sends boxes without frame timing.

```json
{
  "boxes": [
    {"type": "vehicle", "confidence": 0.94, "coord": [120, 240, 310, 180]}
  ]
}
```

The proxy timestamps these boxes with its wall clock when it handles the
report, so placement in the recording is approximate. In on-demand mode,
the sidecar polls `GET /state` and adds boxes to an event already opened by
Reolink's push channel.

### External detector video and RTCP timing

With `--detector external` (or `--external-detector`), `GET /streams` returns the available RTSP URLs
and the timing state for the primary recording:

```json
{
  "recordingSession": "0123456789abcdef0123456789abcdef",
  "timing": "ready",
  "streams": {
    "high": "rtsp://camera/high",
    "low": "rtsp://camera/low"
  }
}
```

The response includes `medium` when a distinct Medium source is available.
The detector chooses a stream. The endpoint returns HTTP 200 with the
available URLs regardless of timing state. Exact timing starts when the
proxy can associate RTCP reference times with the recording's video frames.
It becomes `unavailable` if the recording hasn't supplied a usable mapping
within 10 seconds, or if it stops supplying timed frames. The session is
null until timing is ready. Motion and approximate box reporting can continue
either way.

For exact matching, include the ready `recordingSession`, the frame's RTCP-derived
`captureTimeUs` in microseconds since the Unix epoch, and `boxes` in
`POST /detections`. Both video connections need Sender Reports that map
the same captured frame to the same reference time. If the detector uses
another quality tier, that tier must preserve the same capture timeline.

```json
{
  "recordingSession": "0123456789abcdef0123456789abcdef",
  "captureTimeUs": 1780000000123456,
  "boxes": [
    {
      "type": "vehicle",
      "confidence": 0.94,
      "coord": [120, 240, 310, 180],
      "track_id": 42,
      "zones": ["1"]
    }
  ]
}
```

An external detector can supply `track_id` and zone IDs on each box.
It can also supply `frameReadNs` at the report level to identify the JPEG
when the proxy is configured to fetch exact-frame thumbnails. The proxy
assigns the recording wall-clock time. Leave `frameWallMs` out of external
reports.

Exact timing requires an RTSP recording that copies its video and an FFmpeg
build that exposes producer reference time in its `framecrc` muxer. The
recording path checks for that packet metadata before accepting the capture
time. If the source or FFmpeg cannot supply it, recording continues and
exact timing is unavailable.
For approximate placement, omit both `recordingSession` and `captureTimeUs`
from the report. The proxy uses the report's arrival time and responds with
`X-Detection-Outcome: arrival_time`. Supply both timing fields together
when requesting exact matching.

If exact timing is supplied, a missing, stale, or out-of-order match returns HTTP 204 with
`X-Detection-Outcome: unmatched_frame`. If processing the report fails,
the endpoint returns HTTP 500. Refresh discovery if the recording restarts.
Empty reports can omit the session and timestamp.

### Object thumbnails

The stock RTSP sink crops a camera snapshot. An external detector can
provide a JPEG of the exact frame it reported. Both paths use
`UnifiCamBase._save_object_crop()` to render the crop and register it with
Protect. The renderer lives on the base class so camera sources that do not
inherit from `RTSPCam` can reuse it.

### Zone reports

`GET /settings` includes a `zones` object with `motion`, `smart`, and
`smartExclude` lists. Each entry has a string `id` and the zone's Protect
settings, including the polygon and any level or sensitivity settings.
The detector applies these settings and echoes the IDs in its reports.
In `POST /motion`, `zones` lists the zones currently active, and an empty
list clears them. In `POST /detections`, each box's `zones` lists the IDs
matched for that picture. The original settings payloads remain available
for older detectors.
