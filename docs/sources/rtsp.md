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

## Camera-side AI filtering

On a loopback AI listener, `GET /settings` returns the latest
`ChangeSmartDetectSettings` and `ChangeSmartMotionSettings` payloads
received from Protect, keyed by message name. The response starts as an
empty object and each key appears as Protect sends its settings.

A standalone detector for a generic RTSP camera applies its own confidence,
class, and zone rules before posting to `/detections`. Each accepted box can
include its `zones` and stable `track_id`. The bundled Reolink sidecar
applies its confidence, class, zone, and movement rules before posting to
the same sink and supplies its own tracker IDs.

`GET /settings?effective=1` returns the effective smart-detection
`objectTypes`, `zones`, and `excludeZones` for detectors that want the
proxy's parsed settings. Each zone includes its `id`, `polygon`, and
`objectTypes`. A null class list leaves all classes eligible.

When running the Reolink sidecar separately, let it reach the same
loopback listener for settings and reports. In Docker, share the proxy's
network namespace as shown in `deploy/docker-compose.yml`. Set Reolink
filtering overrides on the sidecar, for example
`AI_CONFIDENCE_OVERRIDES=animal=0.6`.

A standalone loopback AI listener also accepts `POST /motion` with an active
zone list, such as `{"zones": ["1", "3"]}`. Each report replaces the previous
list. The proxy forwards starts and stops for enabled Protect motion zones.
Motion expires after five seconds without a report. Smart events started by
the standalone detector end after 2.5 seconds without accepted boxes.

For a standalone detector on the same host, enable the AI sink with
`--http-bind-address 127.0.0.1 --ai-sink-port PORT`. Use `POST /motion`
for basic motion and `POST /detections` for smart boxes. An empty zone
list clears basic motion immediately.

## Shared HTTP listeners

All camera sources can enable the legacy `GET /start_motion` and
`GET /stop_motion` endpoints with `--http-api PORT`. The standalone AI sink
continues to use its separate `--ai-sink-port`.

Use `--http-bind-address 127.0.0.1` with `--http-api` or
`--ai-sink-port` when the caller runs on the same host. These endpoints
do not authenticate callers. A bundled sidecar's detection input remains
loopback-only.

## Recording frame timestamps

Use `--recording-timing-port PORT` to receive primary recording timestamps
on loopback UDP. The primary RTSP input must copy H.264 or HEVC video and
supply RTCP Sender Reports. FFmpeg must expose producer reference time in its
`framecrc` output.

Each 32-byte datagram contains a 16-byte recording session ID followed by
the frame's camera capture time in Unix microseconds and its Protect
presentation time in Unix milliseconds. Both integers are signed 64-bit
big-endian values. A new recording process generates a new session ID.
Frames without confirmed source timing produce no datagram. The feed does
not require any changes to the video sent to Protect.

The detector compares the capture timestamp of its decoded frame with this
feed and reports the matched Protect timestamp as `frameWallMs` in
`POST /detections`. If capture timing is unavailable, the detector can omit
`frameWallMs` to use arrival time. A recorder restart changes the session
ID, so the detector should clear cached matches from the previous session.

## Exact-frame detection thumbnails

Set `--detector-thumbnail-port PORT` on any camera source to enable exact-frame
event previews and object crops. A detector can include its positive integer
`frameReadNs` in a `POST /detections` box report. The proxy fetches
`GET /frame/{frameReadNs}` from the detector on loopback and uses the JPEG
for the event preview and any new object crops from the report.

The fetch runs in the background and is limited to one second and 4 MiB.
If the referenced JPEG is missing or invalid, the detection still reaches
Protect. Reports without a frame reference continue to use camera snapshots.
The frame reference identifies the image independently of the box timestamp.

## Recording output buffering

The recording pipeline runs its FLV clock helper with unbuffered Python
output. The helper forwards rewritten tags as it produces them. FFmpeg's
input options and the recording timestamp calculations are unchanged.
