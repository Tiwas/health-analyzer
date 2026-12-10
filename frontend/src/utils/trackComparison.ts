import type { TrackPoint } from '../types/garmin';

export interface ComparableTrack {
  key: string;
  label: string;
  color: string;
  role: string;
  points: TrackPoint[];
  elapsedSec: number[];
  startEpochMs: number | null;
  durationSec: number;
  sourceKind: 'primary' | 'overlay_activity' | 'planned_route';
  activityId?: number;
}

export interface InterpolatedTrackPosition {
  lon: number;
  lat: number;
  ele: number;
  distM: number;
  speedMps: number | null;
  pointIdx: number;
  clampedTimeSec: number;
}

export interface NearestTrackHit {
  elapsedSec: number;
  lon: number;
  lat: number;
  distM: number;
  idx: number;
}

export interface DeviationSummary {
  perPointDeviationM: number[];
  withinCorridorPct: number;
  avgDeviationM: number;
  maxDeviationM: number;
  maxDeviationIdx: number;
  primaryDistM: number;
  referenceDistM: number;
}

export const OVERLAY_PALETTE = [
  '#f43f5e',
  '#a855f7',
  '#14b8a6',
  '#f59e0b',
  '#ec4899',
  '#06b6d4',
];

const EARTH_M_PER_DEG_LAT = 111_320;

export function isValidCoord(lon: number | null | undefined, lat: number | null | undefined): boolean {
  return (
    typeof lon === 'number' &&
    typeof lat === 'number' &&
    Number.isFinite(lon) &&
    Number.isFinite(lat) &&
    lat >= -90 &&
    lat <= 90 &&
    lon >= -180 &&
    lon <= 180
  );
}

/**
 * Compute per-point elapsed seconds from track start (t=0).
 * Uses real UTC timestamps when present (>= 2 valid points); otherwise synthesizes a monotonic
 * walking-pace timeline from cumulative distance so timestamp-less routes/KMLs still sync cleanly.
 */
export function buildElapsedTimeline(points: TrackPoint[]): {
  elapsedSec: number[];
  startEpochMs: number | null;
  durationSec: number;
} {
  const n = points.length;
  if (n === 0) return { elapsedSec: [], startEpochMs: null, durationSec: 0 };
  if (n === 1) {
    const ms = points[0].time ? Date.parse(points[0].time) : NaN;
    return { elapsedSec: [0], startEpochMs: Number.isFinite(ms) ? ms : null, durationSec: 0 };
  }

  const parsedMs: (number | null)[] = points.map((p) => {
    if (!p.time) return null;
    const v = Date.parse(p.time);
    return Number.isFinite(v) ? v : null;
  });

  const validIndices: number[] = [];
  for (let i = 0; i < n; i++) {
    if (parsedMs[i] !== null) validIndices.push(i);
  }

  if (validIndices.length >= 2) {
    const firstValidIdx = validIndices[0];
    const lastValidIdx = validIndices[validIndices.length - 1];
    const totalSpanMs = (parsedMs[lastValidIdx] as number) - (parsedMs[firstValidIdx] as number);
    if (totalSpanMs > 0) {
      const t0 = parsedMs[firstValidIdx] as number;
      const elapsed = new Array<number>(n).fill(0);

      // Fill interior gaps by linear interpolation between valid timestamp anchors
      for (let vIdx = 0; vIdx < validIndices.length; vIdx++) {
        const idx = validIndices[vIdx];
        elapsed[idx] = Math.max(0, ((parsedMs[idx] as number) - t0) / 1000);
        if (vIdx > 0) {
          const prevIdx = validIndices[vIdx - 1];
          const span = idx - prevIdx;
          if (span > 1) {
            const e0 = elapsed[prevIdx];
            const e1 = elapsed[idx];
            for (let k = prevIdx + 1; k < idx; k++) {
              elapsed[k] = e0 + ((e1 - e0) * (k - prevIdx)) / span;
            }
          }
        }
      }

      // Extrapolate leading/trailing points if timestamps started late or ended early
      if (firstValidIdx > 0) {
        for (let k = 0; k < firstValidIdx; k++) {
          elapsed[k] = 0;
        }
      }
      if (lastValidIdx < n - 1) {
        const endVal = elapsed[lastValidIdx];
        for (let k = lastValidIdx + 1; k < n; k++) {
          elapsed[k] = endVal;
        }
      }

      // Enforce monotonic non-decreasing timestamps
      for (let i = 1; i < n; i++) {
        if (elapsed[i] < elapsed[i - 1]) elapsed[i] = elapsed[i - 1];
      }
      return {
        elapsedSec: elapsed,
        startEpochMs: t0,
        durationSec: elapsed[n - 1],
      };
    }
  }

  // Fallback for planned routes or timestamp-less KMLs: synthesize from distance at ~1.4 m/s
  const totalDist = points[n - 1].dist_m || 0;
  const elapsed = new Array<number>(n);
  if (totalDist > 1) {
    const assumedSpeedMps = 1.4;
    for (let i = 0; i < n; i++) {
      elapsed[i] = Math.max(0, (points[i].dist_m || 0) / assumedSpeedMps);
      if (i > 0 && elapsed[i] < elapsed[i - 1]) elapsed[i] = elapsed[i - 1];
    }
  } else {
    for (let i = 0; i < n; i++) {
      elapsed[i] = i * 2;
    }
  }
  return {
    elapsedSec: elapsed,
    startEpochMs: null,
    durationSec: elapsed[n - 1],
  };
}

/** Convert `[lon, lat, ele?][]` (e.g. a PlannedRoute) into `TrackPoint[]` with cumulative `dist_m`. */
export function coordsToTrackPoints(coords: number[][]): TrackPoint[] {
  const out: TrackPoint[] = [];
  let cumDist = 0;
  for (let i = 0; i < coords.length; i++) {
    const c = coords[i];
    if (!c || c.length < 2) continue;
    const lon = Number(c[0]);
    const lat = Number(c[1]);
    if (!isValidCoord(lon, lat)) continue;
    const ele = c.length >= 3 && Number.isFinite(Number(c[2])) ? Number(c[2]) : null;
    if (out.length > 0) {
      const prev = out[out.length - 1];
      cumDist += approxDistanceM(prev.lon, prev.lat, lon, lat);
    }
    out.push({
      lat,
      lon,
      ele_raw: ele,
      ele_corrected: ele,
      time: null,
      speed_mps: null,
      hr: null,
      cadence: null,
      power: null,
      dist_m: cumDist,
      grade_pct: null,
    });
  }
  return out;
}

export function approxDistanceM(lon1: number, lat1: number, lon2: number, lat2: number): number {
  const avgLatRad = (((lat1 + lat2) * 0.5) * Math.PI) / 180;
  const dx = (lon2 - lon1) * EARTH_M_PER_DEG_LAT * Math.max(0.05, Math.cos(avgLatRad));
  const dy = (lat2 - lat1) * EARTH_M_PER_DEG_LAT;
  return Math.hypot(dx, dy);
}

/** Smoothly interpolate a track's position at `targetElapsedSec` via binary search. */
export function interpolateTrackAtTime(
  track: ComparableTrack,
  targetElapsedSec: number,
): InterpolatedTrackPosition | null {
  const { points, elapsedSec } = track;
  const n = points.length;
  if (n === 0) return null;
  if (n === 1 || targetElapsedSec <= elapsedSec[0]) {
    const p = points[0];
    return {
      lon: p.lon,
      lat: p.lat,
      ele: p.ele_corrected ?? p.ele_raw ?? 0,
      distM: p.dist_m ?? 0,
      speedMps: p.speed_mps,
      pointIdx: 0,
      clampedTimeSec: elapsedSec[0] ?? 0,
    };
  }
  if (targetElapsedSec >= elapsedSec[n - 1]) {
    const p = points[n - 1];
    return {
      lon: p.lon,
      lat: p.lat,
      ele: p.ele_corrected ?? p.ele_raw ?? 0,
      distM: p.dist_m ?? 0,
      speedMps: p.speed_mps,
      pointIdx: n - 1,
      clampedTimeSec: elapsedSec[n - 1],
    };
  }

  let lo = 0;
  let hi = n - 1;
  while (lo + 1 < hi) {
    const mid = (lo + hi) >> 1;
    if (elapsedSec[mid] <= targetElapsedSec) lo = mid;
    else hi = mid;
  }

  const t0 = elapsedSec[lo];
  const t1 = elapsedSec[hi];
  const frac = t1 > t0 ? (targetElapsedSec - t0) / (t1 - t0) : 0;
  const p0 = points[lo];
  const p1 = points[hi];
  const ele0 = p0.ele_corrected ?? p0.ele_raw ?? 0;
  const ele1 = p1.ele_corrected ?? p1.ele_raw ?? 0;
  const spd0 = p0.speed_mps;
  const spd1 = p1.speed_mps;
  const speedMps =
    spd0 !== null && spd1 !== null ? spd0 + (spd1 - spd0) * frac : (spd0 ?? spd1);

  return {
    lon: p0.lon + (p1.lon - p0.lon) * frac,
    lat: p0.lat + (p1.lat - p0.lat) * frac,
    ele: ele0 + (ele1 - ele0) * frac,
    distM: (p0.dist_m ?? 0) + ((p1.dist_m ?? 0) - (p0.dist_m ?? 0)) * frac,
    speedMps,
    pointIdx: frac >= 0.5 ? hi : lo,
    clampedTimeSec: targetElapsedSec,
  };
}

/**
 * Project a dragged map position `(lon, lat)` onto the closest point along `track` so users can
 * drag a track's live marker visually onto a reference feature and compute the exact time offset.
 */
export function findNearestPointOnTrack(
  track: ComparableTrack,
  lon: number,
  lat: number,
): NearestTrackHit | null {
  const { points, elapsedSec } = track;
  const n = points.length;
  if (n === 0) return null;
  if (n === 1) {
    return {
      elapsedSec: elapsedSec[0] ?? 0,
      lon: points[0].lon,
      lat: points[0].lat,
      distM: approxDistanceM(lon, lat, points[0].lon, points[0].lat),
      idx: 0,
    };
  }

  const cosLat = Math.max(0.05, Math.cos((lat * Math.PI) / 180));
  const scaleX = EARTH_M_PER_DEG_LAT * cosLat;
  const scaleY = EARTH_M_PER_DEG_LAT;

  let bestDistSq = Infinity;
  let bestHit: NearestTrackHit = {
    elapsedSec: elapsedSec[0] ?? 0,
    lon: points[0].lon,
    lat: points[0].lat,
    distM: Infinity,
    idx: 0,
  };

  for (let i = 0; i < n - 1; i++) {
    const a = points[i];
    const b = points[i + 1];
    const ax = (a.lon - lon) * scaleX;
    const ay = (a.lat - lat) * scaleY;
    const bx = (b.lon - lon) * scaleX;
    const by = (b.lat - lat) * scaleY;
    const vx = bx - ax;
    const vy = by - ay;
    const lenSq = vx * vx + vy * vy;
    const t = lenSq > 1e-9 ? Math.max(0, Math.min(1, -(ax * vx + ay * vy) / lenSq)) : 0;
    const px = ax + vx * t;
    const py = ay + vy * t;
    const distSq = px * px + py * py;
    if (distSq < bestDistSq) {
      bestDistSq = distSq;
      bestHit = {
        elapsedSec: elapsedSec[i] + (elapsedSec[i + 1] - elapsedSec[i]) * t,
        lon: a.lon + (b.lon - a.lon) * t,
        lat: a.lat + (b.lat - a.lat) * t,
        distM: Math.sqrt(distSq),
        idx: t >= 0.5 ? i + 1 : i,
      };
    }
  }
  return bestHit;
}

/**
 * Compute shortest cross-track distance (in meters) from each point in `subjectPoints` to the
 * nearest segment on `referencePoints` (e.g. a laid-out training track vs. dog's actual track).
 */
export function computeCrossTrackDeviations(
  subjectPoints: TrackPoint[],
  referencePoints: TrackPoint[],
  toleranceM: number,
): DeviationSummary | null {
  if (subjectPoints.length === 0 || referencePoints.length < 2) return null;

  // Downsample dense reference polylines gently (> 1200 pts) to keep interactive dragging instantaneous
  const refStep = referencePoints.length > 1200 ? Math.ceil(referencePoints.length / 1200) : 1;
  const refPts: TrackPoint[] = [];
  for (let i = 0; i < referencePoints.length; i += refStep) {
    refPts.push(referencePoints[i]);
  }
  if (refPts[refPts.length - 1] !== referencePoints[referencePoints.length - 1]) {
    refPts.push(referencePoints[referencePoints.length - 1]);
  }

  const originLat = referencePoints[0].lat;
  const originLon = referencePoints[0].lon;
  const cosLat = Math.max(0.05, Math.cos((originLat * Math.PI) / 180));
  const scaleX = EARTH_M_PER_DEG_LAT * cosLat;
  const scaleY = EARTH_M_PER_DEG_LAT;

  const refXY = refPts.map((p) => [(p.lon - originLon) * scaleX, (p.lat - originLat) * scaleY] as const);
  const segCount = refXY.length - 1;

  const perPointDeviationM = new Array<number>(subjectPoints.length);
  let withinCount = 0;
  let sumDev = 0;
  let maxDev = 0;
  let maxIdx = 0;

  for (let s = 0; s < subjectPoints.length; s++) {
    const sp = subjectPoints[s];
    const sx = (sp.lon - originLon) * scaleX;
    const sy = (sp.lat - originLat) * scaleY;
    let bestSq = Infinity;

    for (let r = 0; r < segCount; r++) {
      const [ax, ay] = refXY[r];
      const [bx, by] = refXY[r + 1];
      const vx = bx - ax;
      const vy = by - ay;
      const lenSq = vx * vx + vy * vy;
      const t = lenSq > 1e-9 ? Math.max(0, Math.min(1, ((sx - ax) * vx + (sy - ay) * vy) / lenSq)) : 0;
      const dx = sx - (ax + vx * t);
      const dy = sy - (ay + vy * t);
      const dSq = dx * dx + dy * dy;
      if (dSq < bestSq) bestSq = dSq;
    }

    const dev = Math.sqrt(bestSq);
    perPointDeviationM[s] = Number(dev.toFixed(1));
    sumDev += dev;
    if (dev <= toleranceM) withinCount += 1;
    if (dev > maxDev) {
      maxDev = dev;
      maxIdx = s;
    }
  }

  const primaryDistM = subjectPoints[subjectPoints.length - 1].dist_m || 0;
  const referenceDistM = referencePoints[referencePoints.length - 1].dist_m || 0;

  return {
    perPointDeviationM,
    withinCorridorPct: Math.round((withinCount / subjectPoints.length) * 100),
    avgDeviationM: Number((sumDev / subjectPoints.length).toFixed(1)),
    maxDeviationM: Number(maxDev.toFixed(1)),
    maxDeviationIdx: maxIdx,
    primaryDistM,
    referenceDistM,
  };
}

/**
 * Compute default time offset (in seconds) for a track relative to the reference track:
 * - If both have real UTC timestamps within 6 hours (same session, e.g. Alpha handler + dogs),
 *   preserve their real-world clock synchronization (`offset = (refStart - trackStart) / 1000`).
 * - If they come from different sessions/days (or lack timestamps), align their starts to `0s`.
 */
export function computeInitialTrackOffsetSec(
  track: ComparableTrack,
  referenceTrack: ComparableTrack | null,
): number {
  if (!referenceTrack || track.key === referenceTrack.key) return 0;
  if (track.startEpochMs !== null && referenceTrack.startEpochMs !== null) {
    const diffSec = Math.round((referenceTrack.startEpochMs - track.startEpochMs) / 1000);
    if (Math.abs(diffSec) <= 6 * 3600) {
      return diffSec;
    }
  }
  return 0;
}

/** Format a signed time difference in seconds, e.g. `±0s`, `+26s`, `-19s`, `+2m 05s`. */
export function formatSignedOffset(offsetSec: number, minShort: string, secShort: string): string {
  const rounded = Math.round(offsetSec);
  if (rounded === 0) return `±0${secShort}`;
  const sign = rounded > 0 ? '+' : '-';
  const abs = Math.abs(rounded);
  if (abs < 60) return `${sign}${abs}${secShort}`;
  const mins = Math.floor(abs / 60);
  const secs = abs % 60;
  return `${sign}${mins}${minShort} ${secs.toString().padStart(2, '0')}${secShort}`;
}

/**
 * Compute center and Web Mercator zoom level that keeps every active unit marker comfortably
 * visible inside the map viewport during parallel multi-track replay.
 */
export function computeMultiMarkerViewport(
  positions: { lon: number; lat: number }[],
  containerWidth: number,
  containerHeight: number,
  maxZoom: number,
  pitchDeg: number,
): { center: [number, number]; zoom: number } | null {
  if (positions.length === 0) return null;
  let minLon = Infinity;
  let maxLon = -Infinity;
  let minLat = Infinity;
  let maxLat = -Infinity;

  for (const p of positions) {
    if (!isValidCoord(p.lon, p.lat)) continue;
    if (p.lon < minLon) minLon = p.lon;
    if (p.lon > maxLon) maxLon = p.lon;
    if (p.lat < minLat) minLat = p.lat;
    if (p.lat > maxLat) maxLat = p.lat;
  }
  if (!Number.isFinite(minLon)) return null;

  const center: [number, number] = [(minLon + maxLon) * 0.5, (minLat + maxLat) * 0.5];
  if (positions.length === 1 || containerWidth <= 0 || containerHeight <= 0) {
    return { center, zoom: maxZoom };
  }

  const latSpanDeg = Math.max(0.00025, maxLat - minLat);
  const lonSpanDeg = Math.max(0.00025, maxLon - minLon);
  const cosLat = Math.max(0.05, Math.cos((center[1] * Math.PI) / 180));

  // Leave generous margin (26% horizontal, extra vertical margin when tilted in 3D)
  const usableW = Math.max(120, containerWidth * 0.58);
  const pitchScale = Math.max(0.38, Math.cos((Math.min(72, Math.max(0, pitchDeg)) * Math.PI) / 180));
  const usableH = Math.max(100, containerHeight * 0.54 * pitchScale);

  // At zoom z, 512 * 2^z pixels span 360 deg longitude (MapLibre 512px tile scale)
  const zoomLon = Math.log2((usableW * 360) / (lonSpanDeg * 512));
  const zoomLat = Math.log2((usableH * 360 * cosLat) / (latSpanDeg * 512));
  const fitZoom = Math.min(maxZoom, zoomLon, zoomLat);

  return {
    center,
    zoom: Math.max(8.5, Math.min(17.5, fitZoom)),
  };
}
