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

## Timing external detection boxes

With `--external-detector`, an H.264 detector reading the same encoded pictures
as the primary recording stream must send a `pictureId` with its boxes in
`POST /detections`. The proxy looks up that picture on the recording clock and
uses its presentation timestamp when sending the boxes to Protect. If the
picture cannot be matched before the deadline, the proxy skips the boxes and
returns HTTP 204 with `X-Detection-Outcome: unmatched_frame`.

The picture ID is the lowercase hex SHA-256 digest of the type 1 and 5 NAL
units, in order. Strip trailing zero bytes from each unit and prefix it with
its four-byte big-endian length before hashing. Transcoding changes the digest.
Empty reports can omit the picture ID.
