// Apply the Reolink-specific policy before sending a shared detection report.
const TRACK_EXPIRY_MS = 3_000;
const STATIONARY_EXPIRY_MS = 60_000;
const SETTINGS_REFRESH_MS = 1_000;

function contains(zone, type, x, y) {
  if (zone.objectTypes !== null && !zone.objectTypes.includes(type)) return false;
  const { polygon } = zone;
  let inside = false;
  for (let i = 0, j = polygon.length - 1; i < polygon.length; j = i++) {
    const [xi, yi] = polygon[i];
    const [xj, yj] = polygon[j];
    if ((yi > y) !== (yj > y) && x < ((xj - xi) * (y - yi)) / (yj - yi) + xi) {
      inside = !inside;
    }
  }
  return inside;
}

export class ReolinkBoxPolicy {
  tracks = [];
  trackSequence = 0;

  constructor(onDemand, env = {}) {
    this.onDemand = onDemand;
    this.classes = new Set(
      (env.AI_CLASSES ?? "person,vehicle,animal").split(",").map(name => name.trim()),
    );
    this.minConfidence = Number(env.AI_MIN_CONFIDENCE ?? 0.75);
    this.minMovement = Number(env.AI_MIN_MOVEMENT ?? 10);
    this.boxRatio = Number(env.AI_MOVEMENT_BOX_RATIO ?? 0.25);
    this.movementReports = Number(env.AI_MOVEMENT_REPORTS ?? 2);
    this.overrides = new Map();
    for (const entry of (env.AI_CONFIDENCE_OVERRIDES ?? "").split(",")) {
      const [kind, value] = entry.split("=");
      if (value?.trim() && Number.isFinite(Number(value))) {
        this.overrides.set(kind.trim(), Number(value));
      }
    }
  }

  filter(boxes, settings, now = Date.now()) {
    this.tracks = this.tracks.filter(track =>
      now - track.seen < (track.moving ? TRACK_EXPIRY_MS : STATIONARY_EXPIRY_MS),
    );
    const accepted = [];
    for (const box of boxes) {
      if (box.coord?.length !== 4) continue;
      const [left, top, width, height] = box.coord;
      const x = left + width / 2;
      const y = top + height / 2;
      const track = this.track(box.type, x, y, width, height, now);
      if (!track.moving && !this.onDemand) continue;
      if (!this.classes.has(box.type)) continue;
      if (settings.objectTypes !== null && !settings.objectTypes.includes(box.type)) continue;

      const confidence = box.confidence ?? 0.8;
      const cutoff = this.onDemand ? 0.2 : (this.overrides.get(box.type) ?? this.minConfidence);
      if (confidence < cutoff) continue;

      let zones = null;
      if (settings.zones !== null) {
        if (settings.excludeZones?.some(zone => contains(zone, box.type, x, y))) continue;
        if (settings.zones.length) {
          zones = settings.zones.filter(zone => contains(zone, box.type, x, y)).map(zone => zone.id);
          if (!zones.length) continue;
        }
      }
      accepted.push({ ...box, confidence, zones, track_id: track.id });
    }
    return accepted;
  }

  track(type, x, y, width, height, now) {
    let closest = this.onDemand ? 250 : 60;
    let track;
    for (const candidate of this.tracks) {
      if (candidate.type !== type) continue;
      const distance = Math.abs(candidate.x - x) + Math.abs(candidate.y - y);
      if (distance < closest) {
        closest = distance;
        track = candidate;
      }
    }
    if (!track) {
      track = { id: ++this.trackSequence, type, originX: x, originY: y, moving: false, streak: 0 };
      this.tracks.push(track);
    }
    Object.assign(track, { x, y, seen: now });
    if (!track.moving) {
      const displacement = Math.abs(track.originX - x) + Math.abs(track.originY - y);
      const threshold = Math.max(this.minMovement, this.boxRatio * Math.min(width, height));
      track.streak = displacement >= threshold ? track.streak + 1 : 0;
      track.moving = (!this.onDemand && this.minMovement === 0) || track.streak >= this.movementReports;
    }
    return track;
  }
}

export function createBoxReporter(sink, onDemand, env) {
  const policy = new ReolinkBoxPolicy(onDemand, env);
  const settingsUrl = new URL("settings?effective=1", sink);
  let settings;
  let lastRead = -Infinity;
  return async function report(boxes) {
    if (Date.now() - lastRead >= SETTINGS_REFRESH_MS) {
      lastRead = Date.now();
      try {
        const response = await fetch(settingsUrl, { signal: AbortSignal.timeout(750), redirect: "error" });
        if (response.ok) {
          const value = await response.json();
          if (["objectTypes", "zones", "excludeZones"].every(
            key => value[key] === null || Array.isArray(value[key]),
          )) settings = value;
        }
      } catch {
        // Keep the last settings across a brief interruption.
      }
    }
    const response = await fetch(sink, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ boxes: settings ? policy.filter(boxes, settings) : [] }),
      signal: AbortSignal.timeout(1_000),
    });
    if (!response.ok) throw new Error(`detection report returned HTTP ${response.status}`);
  };
}
