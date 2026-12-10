import type { TrackPoint } from '../types/garmin';

export type TrackTimeSource = 'recorded' | 'estimated';

export type InitialOffsetReason = 'timestamps' | 'estimated_time' | 'gap_exceeded';

export interface InitialTrackOffset {
  offsetSec: number;
  fromTimestamps: boolean;
  reason: InitialOffsetReason;
}

export interface ComparableTrack {
  key: string;
  label: string;
  color: string;
  role: string;
  points: TrackPoint[];
  elapsedSec: number[];
  startEpochMs: number | null;
  durationSec: number;
  timeSource: TrackTimeSource;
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
  timeSource: TrackTimeSource;
} {
  const n = points.length;
  if (n === 0) return { elapsedSec: [], startEpochMs: null, durationSec: 0, timeSource: 'estimated' };
  if (n === 1) {
    const ms = points[0].time ? Date.parse(points[0].time) : NaN;
    const valid = Number.isFinite(ms);
    return {
      elapsedSec: [0],
      startEpochMs: valid ? ms : null,
      durationSec: 0,
      timeSource: valid ? 'recorded' : 'estimated',
    };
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
        timeSource: 'recorded',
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
    timeSource: 'estimated',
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
 * Compute exact shortest cross-track distance (in meters) from each point in `subjectPoints` to the
 * nearest original segment on `referencePoints`, accelerated by a flat-array Bounding Volume
 * Hierarchy (BVH) so both nearby and geographically distant long tracks resolve in milliseconds
 * without losing any reference geometry.
 */
export function computeCrossTrackDeviations(
  subjectPoints: TrackPoint[],
  referencePoints: TrackPoint[],
  toleranceM: number,
): DeviationSummary | null {
  if (subjectPoints.length === 0 || referencePoints.length < 2) return null;

  const originLat = referencePoints[0].lat;
  const originLon = referencePoints[0].lon;
  const cosLat = Math.max(0.05, Math.cos((originLat * Math.PI) / 180));
  const scaleX = EARTH_M_PER_DEG_LAT * cosLat;
  const scaleY = EARTH_M_PER_DEG_LAT;

  const nRef = referencePoints.length;
  const refX = new Float64Array(nRef);
  const refY = new Float64Array(nRef);
  for (let i = 0; i < nRef; i++) {
    refX[i] = (referencePoints[i].lon - originLon) * scaleX;
    refY[i] = (referencePoints[i].lat - originLat) * scaleY;
  }

  const segCount = nRef - 1;
  const pointToSegDistSq = (sx: number, sy: number, r: number): number => {
    const ax = refX[r];
    const ay = refY[r];
    const vx = refX[r + 1] - ax;
    const vy = refY[r + 1] - ay;
    const lenSq = vx * vx + vy * vy;
    const t = lenSq > 1e-9 ? Math.max(0, Math.min(1, ((sx - ax) * vx + (sy - ay) * vy) / lenSq)) : 0;
    const dx = sx - (ax + vx * t);
    const dy = sy - (ay + vy * t);
    return dx * dx + dy * dy;
  };

  // Build flat-array BVH over polyline segments (midpoint index split exploits polyline coherence)
  const LEAF_SIZE = 8;
  const maxNodes = Math.max(1, segCount * 2);
  const bMinX = new Float64Array(maxNodes);
  const bMaxX = new Float64Array(maxNodes);
  const bMinY = new Float64Array(maxNodes);
  const bMaxY = new Float64Array(maxNodes);
  const leftChild = new Int32Array(maxNodes).fill(-1);
  const rightChild = new Int32Array(maxNodes).fill(-1);
  const segStart = new Int32Array(maxNodes);
  const segEnd = new Int32Array(maxNodes);
  let nodeCount = 0;

  const buildBvh = (start: number, end: number): number => {
    const idx = nodeCount++;
    segStart[idx] = start;
    segEnd[idx] = end;

    if (end - start <= LEAF_SIZE) {
      let minX = Infinity;
      let maxX = -Infinity;
      let minY = Infinity;
      let maxY = -Infinity;
      for (let r = start; r <= end; r++) {
        const x = refX[r];
        const y = refY[r];
        if (x < minX) minX = x;
        if (x > maxX) maxX = x;
        if (y < minY) minY = y;
        if (y > maxY) maxY = y;
      }
      bMinX[idx] = minX;
      bMaxX[idx] = maxX;
      bMinY[idx] = minY;
      bMaxY[idx] = maxY;
      return idx;
    }

    const mid = (start + end) >> 1;
    const l = buildBvh(start, mid);
    const r = buildBvh(mid, end);
    leftChild[idx] = l;
    rightChild[idx] = r;
    bMinX[idx] = bMinX[l] < bMinX[r] ? bMinX[l] : bMinX[r];
    bMaxX[idx] = bMaxX[l] > bMaxX[r] ? bMaxX[l] : bMaxX[r];
    bMinY[idx] = bMinY[l] < bMinY[r] ? bMinY[l] : bMinY[r];
    bMaxY[idx] = bMaxY[l] > bMaxY[r] ? bMaxY[l] : bMaxY[r];
    return idx;
  };

  const root = buildBvh(0, segCount);

  const boxDistSq = (sx: number, sy: number, node: number): number => {
    const dx = sx < bMinX[node] ? bMinX[node] - sx : sx > bMaxX[node] ? sx - bMaxX[node] : 0;
    const dy = sy < bMinY[node] ? bMinY[node] - sy : sy > bMaxY[node] ? sy - bMaxY[node] : 0;
    return dx * dx + dy * dy;
  };

  const stackNode = new Int32Array(128);
  const stackDist = new Float64Array(128);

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

    let top = 0;
    stackNode[top] = root;
    stackDist[top] = boxDistSq(sx, sy, root);
    top += 1;

    while (top > 0) {
      top -= 1;
      if (stackDist[top] >= bestSq) continue;
      const node = stackNode[top];
      const l = leftChild[node];
      if (l === -1) {
        const start = segStart[node];
        const end = segEnd[node];
        for (let r = start; r < end; r++) {
          const dSq = pointToSegDistSq(sx, sy, r);
          if (dSq < bestSq) bestSq = dSq;
        }
      } else {
        const r = rightChild[node];
        const dl = boxDistSq(sx, sy, l);
        const dr = boxDistSq(sx, sy, r);
        // Push farther child first so the closer child is popped and tightens bestSq immediately
        if (dl < dr) {
          if (dr < bestSq) {
            stackNode[top] = r;
            stackDist[top] = dr;
            top += 1;
          }
          if (dl < bestSq) {
            stackNode[top] = l;
            stackDist[top] = dl;
            top += 1;
          }
        } else {
          if (dl < bestSq) {
            stackNode[top] = l;
            stackDist[top] = dl;
            top += 1;
          }
          if (dr < bestSq) {
            stackNode[top] = r;
            stackDist[top] = dr;
            top += 1;
          }
        }
      }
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
): InitialTrackOffset {
  if (!referenceTrack || track.key === referenceTrack.key) {
    return { offsetSec: 0, fromTimestamps: true, reason: 'timestamps' };
  }
  if (
    track.timeSource === 'recorded' &&
    referenceTrack.timeSource === 'recorded' &&
    track.startEpochMs !== null &&
    referenceTrack.startEpochMs !== null
  ) {
    const diffSec = Math.round((referenceTrack.startEpochMs - track.startEpochMs) / 1000);
    if (Math.abs(diffSec) <= 6 * 3600) {
      return { offsetSec: diffSec, fromTimestamps: true, reason: 'timestamps' };
    }
    return { offsetSec: 0, fromTimestamps: false, reason: 'gap_exceeded' };
  }
  return { offsetSec: 0, fromTimestamps: false, reason: 'estimated_time' };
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
 * Compute center and Web Mercator zoom level (accounting for camera bearing and 3D pitch)
 * that keeps every active unit marker comfortably visible inside the map viewport during parallel replay.
 */
export function computeMultiMarkerViewport(
  positions: { lon: number; lat: number }[],
  containerWidth: number,
  containerHeight: number,
  maxZoom: number,
  pitchDeg: number,
  bearingDeg = 0,
): { center: [number, number]; zoom: number } | null {
  const valid = positions.filter((p) => isValidCoord(p.lon, p.lat));
  if (valid.length === 0) return null;

  const toMercator = (lon: number, lat: number): [number, number] => {
    const clampedLat = Math.max(-85.051129, Math.min(85.051129, lat));
    const rad = (clampedLat * Math.PI) / 180;
    const x = (lon + 180) / 360;
    const y = (1 - Math.log(Math.tan(rad) + 1 / Math.cos(rad)) / Math.PI) / 2;
    return [x, y];
  };

  const fromMercator = (x: number, y: number): [number, number] => {
    const lon = x * 360 - 180;
    const n = Math.PI - 2 * Math.PI * y;
    const lat = (180 / Math.PI) * Math.atan(Math.sinh(n));
    return [lon, lat];
  };

  const mercPts = valid.map((p) => toMercator(p.lon, p.lat));
  if (mercPts.length === 1 || containerWidth <= 0 || containerHeight <= 0) {
    return { center: [valid[0].lon, valid[0].lat], zoom: maxZoom };
  }

  // Rotate Mercator offsets by -bearing so X aligns with screen horizontal and Y with screen vertical
  const bRad = (bearingDeg * Math.PI) / 180;
  const cosB = Math.cos(bRad);
  const sinB = Math.sin(bRad);

  let minRx = Infinity;
  let maxRx = -Infinity;
  let minRy = Infinity;
  let maxRy = -Infinity;
  const originX = mercPts[0][0];
  const originY = mercPts[0][1];

  for (const [mx, my] of mercPts) {
    const dx = mx - originX;
    const dy = my - originY;
    const rx = dx * cosB + dy * sinB;
    const ry = -dx * sinB + dy * cosB;
    if (rx < minRx) minRx = rx;
    if (rx > maxRx) maxRx = rx;
    if (ry < minRy) minRy = ry;
    if (ry > maxRy) maxRy = ry;
  }

  // Inverse-rotate the rotated bounding box center back to world Mercator coordinates
  const midRx = (minRx + maxRx) * 0.5;
  const midRy = (minRy + maxRy) * 0.5;
  const centerMx = originX + (midRx * cosB - midRy * sinB);
  const centerMy = originY + (midRx * sinB + midRy * cosB);
  const center = fromMercator(centerMx, centerMy);

  const spanX = Math.max(1e-7, maxRx - minRx);
  const spanY = Math.max(1e-7, maxRy - minRy);

  // Leave generous margin (horizontal + extra vertical margin when tilted in 3D)
  const usableW = Math.max(120, containerWidth * 0.58);
  const pitchScale = Math.max(0.38, Math.cos((Math.min(72, Math.max(0, pitchDeg)) * Math.PI) / 180));
  const usableH = Math.max(100, containerHeight * 0.54 * pitchScale);

  // MapLibre 512px tile scale: full world [0, 1] spans 512 * 2^z pixels
  const zoomX = Math.log2(usableW / (spanX * 512));
  const zoomY = Math.log2(usableH / (spanY * 512));
  const fitZoom = Math.min(maxZoom, zoomX, zoomY);

  return {
    center,
    zoom: Math.max(1, Math.min(17.5, fitZoom)),
  };
}
