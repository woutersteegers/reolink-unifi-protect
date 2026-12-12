import { createServer } from "node:http";
import { createServer as createMediaServer } from "node:net";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { createInterface } from "node:readline";
import { pathToFileURL } from "node:url";

export const TICKS_PER_MS = 90;
const AAC_SAMPLE_RATES = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050,
  16000, 12000, 11025, 8000, 7350];

class CameraClock {
  reference;
  elapsed = 0;

  stamp(timestamp) {
    if (!Number.isInteger(timestamp) || timestamp < 0 || timestamp > 0xffffffff) return undefined;
    this.reference ??= timestamp;
    const delta = (timestamp - this.reference) | 0;
    if (delta > 0) {
      this.elapsed += delta;
      this.reference = timestamp;
      return 1000 + this.elapsed;
    }
    return 1000 + this.elapsed + delta;
  }
}

class AudioClock {
  stamp(adts, nativeTicks, videoTicks) {
    // Stock eufy-sdk supplies the AAC frame without its camera timestamp.
    // Anchor the first such frame to video, then advance by AAC samples.
    if (adts.length < 7 || adts[0] !== 0xff || (adts[1] & 0xf6) !== 0xf0) return nativeTicks;
    const rate = AAC_SAMPLE_RATES[(adts[2] >> 2) & 15];
    if (rate === undefined) return nativeTicks;
    if (nativeTicks !== undefined || this.rate !== rate) {
      this.origin = nativeTicks ?? videoTicks;
      this.samples = 0;
      this.rate = rate;
    }
    this.origin ??= videoTicks;
    if (this.origin === undefined) return undefined;
    const pts = this.origin + Math.round(this.samples * 90000 / rate);
    this.samples += 1024 * ((adts[6] & 3) + 1);
    return pts;
  }
}

const BUFFER_STEP_MS = 25;

export class FramePacer {
  pending = [];
  lastStamp = { video: -Infinity, audio: -Infinity };
  baselineMs;
  timer;

  constructor(bufferMs, deliver) {
    this.bufferMs = bufferMs;
    this.deliver = deliver;
  }

  push(kind, frame, stamp) {
    if (stamp <= this.lastStamp[kind]) return;
    this.lastStamp[kind] = stamp;
    if (kind === "video") {
      const arrivalOffset = performance.now() - stamp / TICKS_PER_MS;
      this.baselineMs = Math.min(this.baselineMs ?? arrivalOffset, arrivalOffset);
      const delay = arrivalOffset - this.baselineMs;
      const roundedDelay = Math.ceil(delay / BUFFER_STEP_MS) * BUFFER_STEP_MS;
      this.bufferMs = Math.max(this.bufferMs, roundedDelay);
    }
    this.pending.push({ kind, frame, stamp });
    this.pending.sort((a, b) => a.stamp - b.stamp);
    this.flush();
  }

  flush() {
    clearTimeout(this.timer);
    if (this.baselineMs === undefined) return;
    while (this.pending.length) {
      const next = this.pending[0];
      const wait = next.stamp / TICKS_PER_MS + this.baselineMs + this.bufferMs - performance.now();
      if (wait > 0) {
        this.timer = setTimeout(() => this.flush(), Math.ceil(wait));
        this.timer.unref();
        return;
      }
      this.pending.shift();
      this.deliver(next.kind, next.frame, next.stamp);
    }
  }

  close() {
    clearTimeout(this.timer);
    this.pending.length = 0;
  }
}

async function runAdapter() {
  const { EufyMega, FileSessionStore, LoginStatus } = await import(process.env.EUFY_SDK_MODULE ?? "eufy-sdk");
  const stateDir = process.env.EUFY_CAMERA_STATE_DIR;
  const port = Number(process.env.EUFY_CAMERA_PORT ?? 0);
  const mediaSocket = process.env.EUFY_MEDIA_SOCKET;
  if (!stateDir || !mediaSocket || !Number.isInteger(port) || port < 0 || port > 65535) {
    throw new Error("Invalid adapter state directory or port");
  }
  const cameraId = readFileSync(join(stateDir, "camera-id"), "utf8").trim();
  const store = new FileSessionStore(join(stateDir, "eufy-session.json"));
  const savedSession = store.load();
  if (!cameraId || !savedSession?.accountUserId || !savedSession.openudid) {
    throw new Error("Camera ID or reusable Eufy session is missing");
  }

  function errorDetails(value, seen = new WeakSet(), depth = 0) {
    if (value instanceof Error) return { name: value.name, message: value.message, stack: value.stack, code: value.code,
      cause: depth < 5 ? errorDetails(value.cause, seen, depth + 1) : undefined };
    if (Buffer.isBuffer(value)) return { bufferBytes: value.length };
    if (!value || typeof value !== "object") return typeof value === "bigint" ? String(value) : value;
    if (seen.has(value) || depth > 5) return "[bounded]";
    seen.add(value);
    if (Array.isArray(value)) return value.slice(0, 32).map((v) => errorDetails(v, seen, depth + 1));
    return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, errorDetails(v, seen, depth + 1)]));
  }

  function log(event, fields = {}) {
    console.log(JSON.stringify({ event, nodePid: process.pid, ...fields }));
  }

  let sourceId = 0;
  let readerId = 0;
  const metrics = Object.fromEntries(["video", "audio"].map((kind) => [kind,
    { frames: 0, bytes: 0, keyframes: 0, rejectedCodec: 0, lastFrame: undefined, lastKeyframe: undefined, codec: undefined },
  ]));
  const seenCodecs = new Set();

  function health() {
    const now = performance.now();
    const media = Object.fromEntries(Object.entries(metrics).map(([kind, m]) => [kind, {
      frames: m.frames, bytes: m.bytes, keyframes: m.keyframes, rejectedCodec: m.rejectedCodec, codec: m.codec,
      lastFrameAgeSeconds: m.lastFrame === undefined ? null : Number(((now - m.lastFrame) / 1000).toFixed(3)),
      lastKeyframeAgeSeconds: m.lastKeyframe === undefined ? null : Number(((now - m.lastKeyframe) / 1000).toFixed(3)),
    }]));
    return { listening: true, nodePid: process.pid, sourceId, sourceActive: Boolean(source),
      spotlight: Boolean(spotlight), lightOn: light?.isOn,
      opening: Boolean(opening), loggedIn, readers: readers.size, deliveryBufferMs: pacer?.bufferMs,
      outputs: [...readers].map((r) => ({ id: r.id, kind: r.kind, bytes: r.bytes,
        queuedBytes: r.socket.writableLength, started: r.started })), ...media };
  }

  process.on("uncaughtExceptionMonitor", (error) => log("uncaught-exception", { error: errorDetails(error) }));

  const client = new EufyMega({
    store,
    countryCode: savedSession.countryCode,
    openudid: savedSession.openudid,
    autoRealtime: false,
    logger: { debug() {}, info() {}, warn() {}, error() {} },
  });
  client.on("error", (error) => log("client-error", { error: errorDetails(error) }));

  const readers = new Set();
  let source;
  let opening;
  let openingAt;
  let loggedIn = false;
  let deviceReady;
  let light;
  let spotlight;
  let lastLightState;
  let lightTimer;
  let lightWrites = Promise.resolve();
  let lightRequested = false;
  let shuttingDown = false;
  let snapshotInFlight;
  let idleTimer;
  let lastUsableVideoAt;
  let lastUsableKeyframeAt;
  let clock;
  let audioClock;
  let lastVideoClock;
  let pacer;
  const initialDeliveryBufferMs = 200;
  const videoStallMs = 5_000;
  const videoStartMs = 20_000;

  const watchdog = setInterval(() => {
    if (!readers.size) return;
    const now = performance.now();
    const starting = opening && now - openingAt >= videoStartMs;
    const noKeyframe = source && now - (lastUsableKeyframeAt ?? openingAt) >= videoStartMs;
    const stalled = source && lastUsableVideoAt !== undefined && now - lastUsableVideoAt >= videoStallMs;
    if (starting || noKeyframe || stalled) {
      // The proxy supervises this process and reopens the same port. A fresh SDK
      // instance also replaces a P2P session that no longer delivers video.
      console.error(JSON.stringify({ event: "source-watchdog", starting: Boolean(starting),
        noKeyframe: Boolean(noKeyframe), stalled: Boolean(stalled), health: health() }));
      if (!lightRequested) process.exit(1);
      setTimeout(() => process.exit(1), 5000).unref();
      void shutdown().finally(() => process.exit(1));
    }
  }, 1_000);
  watchdog.unref();

  function closeReaders(reason = "source-ended") {
    pacer?.close();
    log("close-readers", { reason, sourceId, count: readers.size });
    for (const { socket } of readers) socket.end();
  }

  function receiveFrame(kind, frame) {
    const m = metrics[kind];
    m.frames++;
    m.bytes += frame.data.length;
    m.lastFrame = performance.now();
    m.codec = frame.codec;
    if (frame.keyframe) { m.keyframes++; m.lastKeyframe = m.lastFrame; }
    if (kind === "video" ? !["h264", "h265"].includes(frame.codec) : frame.codec !== "aac-lc") {
      m.rejectedCodec++;
      const key = kind + ":" + frame.codec;
      if (!seenCodecs.has(key)) { seenCodecs.add(key); log("unsupported-codec", { kind, codec: frame.codec }); }
      return;
    }
    const sourceMs = clock.stamp(frame.sourceTimestamp);
    let ticks = sourceMs === undefined ? undefined : sourceMs * TICKS_PER_MS;
    if (kind === "video" && ticks !== undefined) {
      lastVideoClock = { ticks, arrival: m.lastFrame };
    } else if (kind === "audio") {
      const videoTicks = lastVideoClock && lastVideoClock.ticks
        + Math.round((m.lastFrame - lastVideoClock.arrival) * TICKS_PER_MS);
      ticks = audioClock.stamp(frame.data, ticks, videoTicks);
    }
    if (ticks === undefined) return;
    const previousBufferMs = pacer.bufferMs;
    pacer.push(kind, frame, ticks);
    if (pacer.bufferMs > previousBufferMs) {
      log("delivery-buffer-grown", { sourceId, previousBufferMs, bufferMs: pacer.bufferMs });
    }
  }

  function writeFrame(kind, frame, stamp) {
    if (kind === "video") {
      lastUsableVideoAt = performance.now();
      if (frame.keyframe) lastUsableKeyframeAt = lastUsableVideoAt;
    }
    const header = Buffer.alloc(13);
    // 0/1: H.264, 2: AAC, 3/4: HEVC. Video keyframes use the larger value.
    header[0] = kind === "audio" ? 2 : (frame.codec === "h265" ? 3 : 0) + Number(Boolean(frame.keyframe));
    header.writeBigUInt64BE(BigInt(stamp), 1);
    header.writeUInt32BE(frame.data.length, 9);
    const packet = Buffer.concat([header, frame.data]);
    for (const reader of readers) {
      const { socket } = reader;
      if (socket.destroyed || socket.writableEnded) continue;
      if (!reader.started) {
        if (kind !== "video" || !frame.keyframe) continue;
        reader.started = true;
        clearTimeout(reader.timeout);
        log("reader-first-media", { readerId: reader.id, sourceId });
      }
      if (socket.writableLength > 1024 * 1024) {
        reader.closeReason = "buffer-overflow";
        socket.destroy();
        continue;
      }
      reader.bytes += packet.length;
      socket.write(packet);
    }
  }

  function scheduleIdleStop() {
    clearTimeout(idleTimer);
    if (readers.size > 0 || !source) return;
    log("idle-stop-scheduled", { sourceId });
    idleTimer = setTimeout(() => {
      if (readers.size > 0 || !source) return;
      const handle = source;
      // The SDK can detach this consumer without emitting "stop".
      source = undefined;
      pacer.close();
      log("idle-stop", { sourceId });
      handle.stop();
    }, 5000);
    idleTimer.unref();
  }

  async function connectDevice() {
    if (!loggedIn) {
      log("login-start");
      const result = await client.login();
      log("login-result", { status: result.status });
      if (result.status !== LoginStatus.Ok) throw new Error("Eufy session needs authentication");
      loggedIn = true;
    }
    const device = await client.getDevice(cameraId);
    light = device.light?.();
    if (!shuttingDown && typeof light?.on === "function" && typeof light?.off === "function") {
      client.on("propertyChanged", reportLight);
      spotlight = createInterface({ input: process.stdin });
      spotlight.on("line", (line) => {
        // Local IPC for a paired light. Protect also sends mode-only settings.
        if (line.startsWith("changeLightSettings ")) {
          let settings;
          try { settings = JSON.parse(line.slice("changeLightSettings ".length)); }
          catch { return; }
          const { isLedForceOn, ledDuration = 0 } = settings ?? {};
          if (typeof isLedForceOn === "boolean" && Number.isSafeInteger(ledDuration)
              && ledDuration >= 0 && ledDuration <= 2 ** 31 - 1) {
            requestLight(isLedForceOn, ledDuration).then((result) => {
              if (settings.requestId) log("lightResult", { requestId: settings.requestId, ok: result !== false });
            });
          }
          return;
        }
        const match = /^spotlight (\d+)$/.exec(line);
        const seconds = Number(match?.[1]);
        if (seconds > 0 && seconds * 1000 <= 2 ** 31 - 1) requestLight(true, seconds * 1000);
      });
      spotlight.on("close", shutdown);
      log("spotlight-ready");
      reportLight();
    }
    return device;
  }

  function reportLight() {
    const state = light.isOn;
    if (typeof state !== "boolean" || state === lastLightState) return;
    if (!state) {
      // An app-side OFF ends our timer, even if the app turns the light back on.
      clearTimeout(lightTimer);
      lightRequested = false;
    }
    lastLightState = state;
    log("lightEvent", { body: { state: state ? "on" : "off" } });
  }

  // Serialize writes so a slow OFF can never overtake a later ON. A repeated
  // Protect request renews the timer without cycling the light.
  function requestLight(on, durationMs = 0, retry = true) {
    lightWrites = lightWrites.then(async () => {
      clearTimeout(lightTimer);
      if (!on || shuttingDown) {
        // Explicit OFF also applies to a light switched on in the Eufy app.
        if (lightRequested || !shuttingDown) await light.off();
        lightRequested = false;
        if (light) reportLight();
        return;
      }
      if (!lightRequested || light.isOn === false) {
        lightRequested = true;
        await light.on();
      }
      reportLight();
      // Paired lights use milliseconds. Zero means hold until switched off.
      if (!shuttingDown && lightRequested && durationMs) lightTimer = setTimeout(() => requestLight(false), durationMs);
    }).catch((error) => {
      log("spotlight-failed", { error: errorDetails(error) });
      if (!shuttingDown && retry) lightTimer = setTimeout(() => requestLight(false, 0, false), 1000);
      return false;
    });
    return lightWrites;
  }

  function getDevice() {
    deviceReady ??= connectDevice().catch((error) => {
      deviceReady = undefined;
      throw error;
    });
    return deviceReady;
  }

  async function getCamera() {
    const camera = (await getDevice()).camera?.();
    if (!camera?.live) throw new Error("Eufy camera has no SDK live stream");
    return camera;
  }

  async function getNativeRtspUrl() {
    const device = await getDevice();
    if (process.env.EUFY_TRY_NATIVE_RTSP === "0") return;
    const rtsp = device.rtsp?.();
    if (rtsp?.published !== true) return;
    // The SDK's active URL lookup can enable publishing. Only use it for a
    // stream the device already reports as published.
    return rtsp.url || await client.reportedRtspUrl?.(cameraId);
  }

  async function sendSnapshot(response) {
    snapshotInFlight ??= getCamera()
      .then((camera) => camera.snapshotLive({ timeoutMs: 6500, collectMs: 200 }))
      .finally(() => { snapshotInFlight = undefined; });
    try {
      const { jpeg } = await snapshotInFlight;
      if (response.destroyed) return;
      response.writeHead(200, { "Content-Type": "image/jpeg", "Cache-Control": "no-store" }).end(jpeg);
    } catch (error) {
      log("snapshot-failed", { error: errorDetails(error) });
      if (!response.destroyed) response.writeHead(503).end();
    }
  }

  async function openSource() {
    const id = ++sourceId;
    const started = performance.now();
    log("source-opening", { sourceId: id });
    const camera = await getCamera();
    if (readers.size === 0) return;
    const handle = await camera.live();
    clock = new CameraClock();
    audioClock = new AudioClock();
    lastVideoClock = undefined;
    pacer = new FramePacer(initialDeliveryBufferMs, writeFrame);
    lastUsableVideoAt = lastUsableKeyframeAt = undefined;
    source = handle;
    log("source-open", { sourceId: id, elapsedMs: Math.round(performance.now() - started) });
    const ended = (reason = "stop") => {
      log("source-ended", { sourceId: id, reason, current: source === handle, health: health() });
      if (source !== handle) return;
      source = undefined;
      closeReaders();
    };
    handle.on("video", (frame) => { if (source === handle) receiveFrame("video", frame); });
    handle.on("audio", (frame) => { if (source === handle) receiveFrame("audio", frame); });
    handle.once("stop", () => ended("stop"));
    handle.on("error", (error) => {
      log("source-error", { sourceId: id, error: errorDetails(error) });
      ended("error");
      handle.stop();
    });
    scheduleIdleStop();
  }

  const server = createServer((request, response) => {
    if (request.method === "GET" && request.url === "/healthz") {
      response.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify(health()));
    } else if (request.method === "GET" && request.url === "/snapshot.jpg") {
      void sendSnapshot(response);
    } else {
      response.writeHead(404).end();
    }
  });

  const mediaServer = createMediaServer((socket) => {
    clearTimeout(idleTimer);
    const reader = { socket, kind: "packets", id: ++readerId, started: false, bytes: 0 };
    reader.timeout = setTimeout(() => {
      if (!reader.started) socket.destroy();
    }, 30000);
    readers.add(reader);
    socket.once("error", (error) => log("reader-error", { readerId: reader.id, error: errorDetails(error) }));
    socket.once("close", () => {
      log("reader-close", { readerId: reader.id, sourceId, bytes: reader.bytes,
        reason: reader.closeReason ?? "connection-close" });
      clearTimeout(reader.timeout);
      readers.delete(reader);
      scheduleIdleStop();
    });
    if (!source && !opening) {
      openingAt = performance.now();
      opening = openSource().catch((error) => {
        log("source-open-failed", { sourceId, error: errorDetails(error) });
        closeReaders();
      }).finally(() => { opening = undefined; });
    }
  });
  mediaServer.listen(mediaSocket, () => {
    server.listen(port, "127.0.0.1", async () => {
      const healthPort = server.address().port;
      let timer;
      try {
        const rtspUrl = await Promise.race([
          getNativeRtspUrl(),
          new Promise((resolve) => { timer = setTimeout(resolve, 7000); }),
        ]);
        log("adapter-listening", { port: healthPort, rtspUrl });
      } catch {
        log("adapter-listening", { port: healthPort });
      } finally {
        clearTimeout(timer);
      }
    });
  });


  async function shutdown() {
    if (shuttingDown) return;
    shuttingDown = true;
    clearInterval(watchdog);
    spotlight?.close();
    await requestLight(false);
    client.off("propertyChanged", reportLight);
    log("shutdown-start", { health: health() });
    server.close();
    mediaServer.close();
    closeReaders();
    clearTimeout(idleTimer);
    source?.stop();
    await client.disconnect();
    log("shutdown-complete");
  }
  process.once("SIGTERM", () => void shutdown());
  process.once("SIGINT", () => void shutdown());
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  await runAdapter();
}
