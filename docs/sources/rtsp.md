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
