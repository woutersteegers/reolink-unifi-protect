# How a ring reaches UniFi Protect

Findings from reading `service.js` (Protect's bundled backend) and `/usr/bin/ds`
(its native event daemon), and from test rings against a real Protect 7.x
gateway in December 2026. The module numbers below are the bundler's internal
IDs; find one by searching for its number followed by `(e,t,r){`.

## Summary

| Route | Needs a Protect user | Notification | Call screen / thumbnail | Verified |
|---|---|---|---|---|
| **Camera message** `MCUEventMessage` / `EventRingButtonPressed` (`--ring-via-camera`) | no | yes | event and thumbnail in the feed | yes, on a real gateway |
| Access doorbell endpoint `POST /events/access/action` (`--protect-ring-user`) | yes, scoped to one camera | yes | yes | by the upstream project |
| `updates-ds` frame (removed from the proxy) | no, but needs a tunnel to the gateway's loopback | no | no | yes: only `lastRing` updates |

Use the camera message. It needs no credentials, no tunnel and no extra
service, and it is the same message a real doorbell sends.

## The route that works: a camera message

A UniFi doorbell reports its button on its normal camera connection (the one
that carries `ubnt_avclient_hello`):

```json
{
  "from": "ubnt_avclient",
  "functionName": "MCUEventMessage",
  "inResponseTo": 0,
  "messageId": 85427379,
  "payload": { "eventType": "EventRingButtonPressed" },
  "responseExpected": false,
  "timeStamp": "2026-07-21T13:54:06.440Z",
  "to": "UniFiVideo"
}
```

(The shape comes from a capture of a real doorbell published in
`NorthernMan54/unifi-cam-proxy-kinda`, `EVENTSMARTDETECT_PROTOCOL_NOTES.md`
section 9. The `payload.event` and `payload.doorbell` fields that document
also lists are not in its own capture and are not needed.) `timeStamp` must be
an RFC 3339 string, like every event envelope `ds` parses.

Protect's Node process ignores this message: its `MCUEventMessage` handler
only knows the three battery events. The camera connection on port 7442 is
served by the native `ds` daemon first, and `ds` has a ring module
(`src/services/event_processing/ring/`: `handler.rs`, `snapshot_task.rs`,
`finalizer_task.rs`, `ws_updates.rs`). Its log lines show the pipeline:

1. `RingHandler`: look the camera up by MAC, apply a cooldown, then
   `Ring started for camera <id> (MAC <mac>)`.
2. Send the start frame to Protect over `updates-ds`. Protect logs
   `DS event added … r:ring_event_started`.
3. `RingSnapshotTask`: fetch and store a snapshot.
4. About 10 s after the start the alarm manager sends the push
   (`Sending push for type "doorbell-ring"`).
5. `RingFinalizerTask`: send the end frame about 30 s after the start
   (`r:ring_event_ended`), then save the event.

Observed twice on a gateway running `ds` 7.4.14: one message produced the
event in the feed, the ring tag, and the push.

Requirements:

- the camera must be adopted, with the MAC `ds` knows it by;
- the doorbell flag (`--doorbell`) so Protect treats it as one (its paired
  chimes section appears);
- the proxy rate-limits its own presses to one per 10 s, and `ds` has its own
  cooldown.

## Why the other routes fall short

### `updates-ds` frame

Protect's Node process serves a second WebSocket, subprotocol `updates-ds`,
on loopback only (port 7448 on a Cloud Gateway). The `ds` daemon is its normal
client. A connection is accepted on an `x-mac` header alone (the other
headers of the main camera connection, `camera-mac`, `x-fingerprint`,
`x-connection-host`, `x-ident`, make it answer 403, and an unknown MAC gives
404). Each message is two packets, a header (type 1) and a body (type 2),
each with an 8-byte header `>BBBBI` (type, format 1 = JSON, deflated, unused,
size):

```
header: {"routingType":"genericModelUpdate","modelKey":"event",
         "action":"add","id":"<24 hex>","newUpdateId":"<uuid>"}
body:   {"type":"ring","camera":"<Protect camera id>","start":<ms>}
```

and later `action: "update"` with `{"end": <ms>}`. Module `538055`
(`handleOngoingEventTracking`) accepts it and `onDsEventStart` publishes
`ringButtonPressed`, `ringEvent`, `ringEventStart.received`, a HomeKit state
change, and `updateAndSave({lastRing})`.

Result on a real gateway: the UI's "last ring" time updates and nothing else.
No event is stored, no automation fires, no push is sent. `ds` evidently does
that work itself (it saves the event and the snapshot), so a bare frame from
outside skips it. It also only works through an SSH tunnel to the gateway's
loopback.

### Access doorbell endpoint

`POST /proxy/protect/api/events/access/action` with
`{"action":"door_bell","camera_id":…,"start_time":ms,"end_time":ms}` is the
route the UniFi Access app uses for its intercoms and hubs ("Access
Application Only"). It starts a doorbell call session, which gives the call
screen. It needs a local Protect user (an API key or the adoption token gets
401) with write permission on the camera. See `docs/DOORBELL.md`.

## Event model notes

- `camera.lastRing` is a read-only unix-ms field set when a ring begins.
- `CAMERA_TYPES` has `RING` alongside `MOTION`, `SMART_DETECT_*` and
  `DOOR_ACCESS`; the OpenAPI schema `ringEvent` is
  `{type: "RING", start, end, device}`.
- A ring is not a smart-detect type (those are person, vehicle, package,
  licensePlate, face, animal and the audio alarms).
- The automation builder reads two triggers from a ring: `ring`, and
  `access.doorbell.ring` when the camera's `isDoorbell` flag is set (Protect
  derives it from the camera's `doorbell` feature flag). The doorbell call
  session also emits `access.doorbell.ring` when it starts ringing.
- Chime devices keep their own `lastRing`, separate from the camera's.
