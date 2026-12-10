import { useEffect, type Dispatch, type MutableRefObject, type SetStateAction } from 'react';
import type maplibregl from 'maplibre-gl';
import type { TrackPoint } from '../types/garmin';
import { computeMultiMarkerViewport } from '../utils/trackComparison';

export interface AvoidOffset {
  bearingOffset: number;
  zoomDelta: number;
  pitch: number;
}

function computeBearingDeg(fromLon: number, fromLat: number, toLon: number, toLat: number): number {
  const toRad = Math.PI / 180;
  const lat1 = fromLat * toRad;
  const lat2 = toLat * toRad;
  const dLon = (toLon - fromLon) * toRad;
  const y = Math.sin(dLon) * Math.cos(lat2);
  const x = Math.cos(lat1) * Math.sin(lat2) - Math.sin(lat1) * Math.cos(lat2) * Math.cos(dLon);
  return (((Math.atan2(y, x) * 180) / Math.PI) + 540) % 360 - 180;
}

function getTrackHeadingAt(points: TrackPoint[], idx: number): number | null {
  if (points.length < 2) return null;
  const cur = points[idx];
  if (!cur || !Number.isFinite(cur.lon) || !Number.isFinite(cur.lat)) return null;

  // Look ~40m ahead (or up to 15 points) to smooth out GPS jitter
  let aheadIdx = idx;
  for (let i = idx + 1; i < points.length && i <= idx + 15; i++) {
    aheadIdx = i;
    if ((points[i].dist_m ?? 0) - (cur.dist_m ?? 0) >= 40) break;
  }
  if (aheadIdx > idx) {
    const p2 = points[aheadIdx];
    if (Number.isFinite(p2.lon) && Number.isFinite(p2.lat) && (p2.lon !== cur.lon || p2.lat !== cur.lat)) {
      return computeBearingDeg(cur.lon, cur.lat, p2.lon, p2.lat);
    }
  }
  // At end of track: look back ~40m for final heading
  let backIdx = idx;
  for (let i = idx - 1; i >= 0 && i >= idx - 15; i--) {
    backIdx = i;
    if ((cur.dist_m ?? 0) - (points[i].dist_m ?? 0) >= 40) break;
  }
  if (backIdx < idx) {
    const p1 = points[backIdx];
    if (Number.isFinite(p1.lon) && Number.isFinite(p1.lat) && (p1.lon !== cur.lon || p1.lat !== cur.lat)) {
      return computeBearingDeg(p1.lon, p1.lat, cur.lon, cur.lat);
    }
  }
  return null;
}

function offsetLngLat(lon: number, lat: number, dirDeg: number, distM: number): [number, number] {
  const rad = (dirDeg * Math.PI) / 180;
  const dNorth = distM * Math.cos(rad);
  const dEast = distM * Math.sin(rad);
  const outLat = lat + dNorth / 111320;
  const outLon = lon + dEast / (111320 * Math.max(0.05, Math.cos((lat * Math.PI) / 180)));
  return [outLon, outLat];
}

function evalSightlineMargin(
  map: maplibregl.Map,
  targetLon: number,
  targetLat: number,
  eTarget: number,
  slantDistM: number,
  bearingDeg: number,
  pitchDeg: number,
  exaggeration: number,
): number {
  const rad = (pitchDeg * Math.PI) / 180;
  const horizDist = slantDistM * Math.sin(rad);
  const camAlt = eTarget + slantDistM * Math.cos(rad);
  const exagScale = Math.max(1, exaggeration);
  const backBearing = bearingDeg + 180;

  let minMargin = camAlt - (eTarget + 30 * exagScale);
  const fractions = [0.05, 0.1, 0.16, 0.24, 0.34, 0.45, 0.58, 0.72, 0.86, 1.0, 1.14];
  const lateralOffsetsM = [0, -18, 18];

  for (const f of fractions) {
    const [cx, cy] = offsetLngLat(targetLon, targetLat, backBearing, horizDist * f);
    const rayAlt = f <= 1.0 ? eTarget + 3 + f * (camAlt - (eTarget + 3)) : camAlt;
    const reqClearance = (10 + Math.min(1, f) * 26) * exagScale;
    for (const latOff of lateralOffsetsM) {
      if (latOff !== 0 && f < 0.15) continue;
      const sample: [number, number] =
        latOff === 0 ? [cx, cy] : offsetLngLat(cx, cy, backBearing + 90, latOff);
      const terrainH = map.queryTerrainElevation(sample);
      if (terrainH === null || !Number.isFinite(terrainH)) continue;
      const margin = rayAlt - (terrainH + reqClearance);
      if (margin < minMargin) {
        minMargin = margin;
      }
    }
  }
  return minMargin;
}

function findUnobstructedCamera(
  map: maplibregl.Map,
  lon: number,
  lat: number,
  fallbackEleM: number,
  trackBearing: number,
  desiredZoom: number,
  desiredPitch: number,
  exaggeration: number,
  prevOffset: AvoidOffset,
): { zoom: number; bearing: number; pitch: number; offset: AvoidOffset; currentlyBlocked: boolean } {
  const eTarget = map.queryTerrainElevation([lon, lat]) ?? fallbackEleM * exaggeration;
  const vh = map.getContainer().clientHeight || 540;
  const cosLat = Math.max(0.05, Math.cos((lat * Math.PI) / 180));
  const slantForZoom = (z: number) => (vh * 1.5 * 78271.51696 * cosLat) / Math.pow(2, z);

  const curMargin = evalSightlineMargin(
    map,
    lon,
    lat,
    eTarget,
    slantForZoom(map.getZoom()),
    map.getBearing(),
    map.getPitch(),
    exaggeration,
  );
  const currentlyBlocked = curMargin < 0;

  let bestCand = {
    zoom: desiredZoom,
    bearing: trackBearing,
    pitch: desiredPitch,
    offset: { bearingOffset: 0, zoomDelta: 0, pitch: desiredPitch },
  };
  let bestMargin = -Infinity;

  const evalOffset = (bOff: number, dz: number, p: number) => {
    const clampedZ = Math.max(8, Math.min(17.5, desiredZoom + dz));
    const b = trackBearing + bOff;
    const margin = evalSightlineMargin(
      map,
      lon,
      lat,
      eTarget,
      slantForZoom(clampedZ),
      b,
      p,
      exaggeration,
    );
    const cand = { zoom: clampedZ, bearing: b, pitch: p, offset: { bearingOffset: bOff, zoomDelta: dz, pitch: p } };
    if (margin > bestMargin) {
      bestMargin = margin;
      bestCand = cand;
    }
    return { cand, margin };
  };

  // 1. Nominal view (require extra hysteresis margin before returning from an active detour)
  const hadDetour =
    prevOffset.bearingOffset !== 0 ||
    prevOffset.zoomDelta !== 0 ||
    Math.abs(prevOffset.pitch - desiredPitch) > 2;
  const nom = evalOffset(0, 0, desiredPitch);
  if (nom.margin >= (hadDetour ? 14 : 0)) {
    return { ...nom.cand, currentlyBlocked };
  }

  // 2. Hysteresis: keep previous clear offset if still unobstructed so camera doesn't oscillate left/right
  if (hadDetour) {
    const prevCheck = evalOffset(prevOffset.bearingOffset, prevOffset.zoomDelta, prevOffset.pitch);
    if (prevCheck.margin >= 2) {
      return { ...prevCheck.cand, currentlyBlocked };
    }
  }

  // 3. Orbit sideways (prefer previous side sign first to prevent flicker)
  const sign = prevOffset.bearingOffset < 0 ? -1 : 1;
  const baseAngles = [22, 40, 58, 76, 96];
  const orderedAngles = baseAngles.flatMap((a) => [sign * a, -sign * a]);
  for (const angle of orderedAngles) {
    const res = evalOffset(angle, 0, desiredPitch);
    if (res.margin >= 2) return { ...res.cand, currentlyBlocked };
  }

  // 4. Move closer inside valley in front of the ridge (keeps oblique pitch)
  for (const dz of [0.5, 1.0, 1.5, 2.0]) {
    for (const angle of [0, sign * 25, -sign * 25]) {
      const res = evalOffset(angle, dz, desiredPitch);
      if (res.margin >= 2) return { ...res.cand, currentlyBlocked };
    }
  }

  // 5. Move camera higher & slightly further back while preserving oblique 3D angle (>= 44 deg)
  const pitchSteps = [desiredPitch, 66, 58, 50, 44].filter(
    (p, i, arr) => p <= desiredPitch && arr.indexOf(p) === i,
  );
  for (const p of pitchSteps) {
    for (const dz of [0, -0.6, -1.2, -1.8]) {
      for (const angle of [0, sign * 30, -sign * 30, sign * 60, -sign * 60]) {
        const res = evalOffset(angle, dz, p);
        if (res.margin >= 2) return { ...res.cand, currentlyBlocked };
      }
    }
  }

  return { ...bestCand, currentlyBlocked };
}

export interface ActiveUnitPosition {
  key: string;
  lon: number;
  lat: number;
  ele: number;
}

interface UseTerrainFollowCameraOptions {
  mapRef: MutableRefObject<maplibregl.Map | null>;
  cursorMarkerRef: MutableRefObject<maplibregl.Marker | null>;
  latestBoundsRef: MutableRefObject<maplibregl.LngLatBounds | null>;
  scrubFollowRef: MutableRefObject<boolean>;
  desiredPitchRef: MutableRefObject<number>;
  bearingRef: MutableRefObject<number>;
  pitchRef: MutableRefObject<number>;
  smoothBearingRef: MutableRefObject<number | null>;
  smoothPitchRef: MutableRefObject<number | null>;
  smoothZoomRef: MutableRefObject<number | null>;
  smoothCenterRef: MutableRefObject<[number, number] | null>;
  replayBaseZoomRef: MutableRefObject<number | null>;
  prevAvoidOffsetRef: MutableRefObject<AvoidOffset>;
  autoCameraMoveRef: MutableRefObject<boolean>;
  hoverIdx: number;
  primaryPoints: TrackPoint[];
  activeUnits: ActiveUnitPosition[];
  followCamera: boolean;
  playing: boolean;
  is3D: boolean;
  exaggeration: number;
  setBearing: Dispatch<SetStateAction<number>>;
  setPitch: Dispatch<SetStateAction<number>>;
}

/** Updates active cursor position and steers camera along track (with multi-unit auto-zoom & 3D sightline avoidance). */
export function useTerrainFollowCamera({
  mapRef,
  cursorMarkerRef,
  latestBoundsRef,
  scrubFollowRef,
  desiredPitchRef,
  bearingRef,
  pitchRef,
  smoothBearingRef,
  smoothPitchRef,
  smoothZoomRef,
  smoothCenterRef,
  replayBaseZoomRef,
  prevAvoidOffsetRef,
  autoCameraMoveRef,
  hoverIdx,
  primaryPoints,
  activeUnits,
  followCamera,
  playing,
  is3D,
  exaggeration,
  setBearing,
  setPitch,
}: UseTerrainFollowCameraOptions): void {
  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    if (!primaryPoints.length) {
      // Track was cleared (e.g. dropped after a privacy toggle): do not leave the cursor at its old position
      cursorMarkerRef.current?.remove();
      return;
    }
    const clampedIdx = Math.min(hoverIdx, primaryPoints.length - 1);
    const pt = primaryPoints[clampedIdx];
    if (!pt || !Number.isFinite(pt.lon) || !Number.isFinite(pt.lat)) return;

    const marker = cursorMarkerRef.current;
    if (marker) {
      if (activeUnits.length > 1) {
        marker.remove();
      } else {
        marker.setLngLat([pt.lon, pt.lat]).addTo(map);
      }
    }

    const isScrubFollow = scrubFollowRef.current;
    scrubFollowRef.current = false;

    if (!playing && !isScrubFollow) {
      smoothBearingRef.current = null;
      smoothPitchRef.current = null;
      smoothZoomRef.current = null;
      smoothCenterRef.current = null;
      replayBaseZoomRef.current = null;
      prevAvoidOffsetRef.current = {
        bearingOffset: 0,
        zoomDelta: 0,
        pitch: desiredPitchRef.current,
      };
      return;
    }

    if (followCamera) {
      if (replayBaseZoomRef.current === null) {
        replayBaseZoomRef.current = map.getZoom();
      }
      const baseZoom = replayBaseZoomRef.current;
      const cw = map.getContainer().clientWidth;
      const ch = map.getContainer().clientHeight;
      const isParallel = activeUnits.length >= 2;
      const nominalHeading = getTrackHeadingAt(primaryPoints, clampedIdx) ?? map.getBearing();

      let targetCenter: [number, number] = [pt.lon, pt.lat];
      let targetEle = pt.ele_corrected ?? pt.ele_raw ?? 0;
      let targetZoom = baseZoom;
      let targetBearing = nominalHeading;
      let targetPitch = desiredPitchRef.current;
      let currentlyBlocked = false;

      if (isParallel) {
        const currentBearing = map.getBearing();
        const multiVp = computeMultiMarkerViewport(
          activeUnits,
          cw,
          ch,
          Math.max(baseZoom, 15.2),
          is3D ? desiredPitchRef.current : 0,
          currentBearing,
        );
        if (multiVp) {
          targetCenter = multiVp.center;
          targetZoom = multiVp.zoom;
        }
        const sumEle = activeUnits.reduce((acc, u) => acc + u.ele, 0);
        targetEle = sumEle / activeUnits.length;
        // Keep a calmer heading in parallel multi-unit view so dogs don't spin wildly around the screen
        targetBearing = currentBearing;
      }

      if (is3D && desiredPitchRef.current > 15) {
        const clearCam = findUnobstructedCamera(
          map,
          targetCenter[0],
          targetCenter[1],
          targetEle,
          targetBearing,
          targetZoom,
          desiredPitchRef.current,
          exaggeration,
          prevAvoidOffsetRef.current,
        );
        targetBearing = clearCam.bearing;
        targetZoom = isParallel ? Math.min(clearCam.zoom, targetZoom) : clearCam.zoom;
        targetPitch = clearCam.pitch;
        prevAvoidOffsetRef.current = clearCam.offset;
        currentlyBlocked = clearCam.currentlyBlocked;
      }

      // Snap directly on paused scrubs; while playing escape terrain obstructions quickly (0.65) and smooth normally (0.2)
      const blend = isScrubFollow && !playing ? 1 : currentlyBlocked ? 0.65 : 0.2;
      const curBearing = smoothBearingRef.current ?? map.getBearing();
      const bDelta = (((targetBearing - curBearing) + 540) % 360) - 180;
      const nextBearing = (((curBearing + bDelta * blend) + 540) % 360) - 180;
      smoothBearingRef.current = nextBearing;
      bearingRef.current = Math.round(nextBearing);

      const curZoom = smoothZoomRef.current ?? map.getZoom();
      const nextZoom = curZoom + (targetZoom - curZoom) * blend;
      smoothZoomRef.current = nextZoom;

      const curPitch = smoothPitchRef.current ?? map.getPitch();
      const nextPitch = curPitch + (targetPitch - curPitch) * blend;
      smoothPitchRef.current = nextPitch;
      pitchRef.current = Math.round(nextPitch);

      const curCenter = smoothCenterRef.current ?? [map.getCenter().lng, map.getCenter().lat];
      const nextCenter: [number, number] = isParallel
        ? [
            curCenter[0] + (targetCenter[0] - curCenter[0]) * blend,
            curCenter[1] + (targetCenter[1] - curCenter[1]) * blend,
          ]
        : targetCenter;
      smoothCenterRef.current = nextCenter;

      // Always keep active point(s) centered in parallel view, 3D tilted view, or when track exceeds viewport
      let shouldFollowCenter = isParallel || isScrubFollow || (is3D && desiredPitchRef.current > 20);
      const trackBounds = latestBoundsRef.current;
      if (!shouldFollowCenter && cw > 0 && ch > 0) {
        let trackLargerThanView = false;
        if (trackBounds && !trackBounds.isEmpty()) {
          const swPx = map.project(trackBounds.getSouthWest());
          const nePx = map.project(trackBounds.getNorthEast());
          const minX = Math.min(swPx.x, nePx.x);
          const maxX = Math.max(swPx.x, nePx.x);
          const minY = Math.min(swPx.y, nePx.y);
          const maxY = Math.max(swPx.y, nePx.y);
          trackLargerThanView = minX < 0 || maxX > cw || minY < 0 || maxY > ch;
        }
        const ptPx = map.project([pt.lon, pt.lat]);
        const nearEdge =
          ptPx.x < cw * 0.14 || ptPx.x > cw * 0.86 || ptPx.y < ch * 0.16 || ptPx.y > ch * 0.84;
        shouldFollowCenter = trackLargerThanView || nearEdge;
      }

      let targetCameraEle: number | undefined;
      if (is3D) {
        const curMapCenter = map.getCenter();
        const eleSampleCenter: [number, number] = shouldFollowCenter
          ? nextCenter
          : [curMapCenter.lng, curMapCenter.lat];
        const sampledEle = map.queryTerrainElevation(eleSampleCenter);
        const prevCamEle = map.getCenterElevation();
        const trackEle =
          shouldFollowCenter && Number.isFinite(targetEle) && targetEle !== 0
            ? targetEle * exaggeration
            : null;
        const fallbackEle = trackEle ?? (Number.isFinite(prevCamEle) ? prevCamEle : 0);
        // MapLibre's jumpTo queries DEM elevation at the target zoom tile and silently falls back to 0 m
        // (sea level) whenever that zoom level's DEM tile is not yet cached, plunging the camera under
        // high-altitude terrain. Pass elevation sampled from currently loaded DEM tiles (or fallback).
        if (
          sampledEle !== null &&
          Number.isFinite(sampledEle) &&
          !(sampledEle === 0 && Math.abs(fallbackEle) > 25)
        ) {
          targetCameraEle = sampledEle;
        } else if (Number.isFinite(fallbackEle)) {
          targetCameraEle = fallbackEle;
        }
      }

      autoCameraMoveRef.current = true;
      try {
        map.jumpTo({
          ...(shouldFollowCenter ? { center: nextCenter } : {}),
          ...(targetCameraEle !== undefined ? { elevation: targetCameraEle } : {}),
          bearing: nextBearing,
          ...(is3D || isParallel ? { zoom: nextZoom } : {}),
          ...(is3D ? { pitch: nextPitch } : {}),
        });
        setBearing(Math.round(nextBearing));
        if (is3D) {
          setPitch(Math.round(nextPitch));
        }
      } finally {
        autoCameraMoveRef.current = false;
      }
    }
  }, [
    hoverIdx,
    primaryPoints,
    activeUnits,
    followCamera,
    playing,
    is3D,
    exaggeration,
    mapRef,
    cursorMarkerRef,
    latestBoundsRef,
    scrubFollowRef,
    desiredPitchRef,
    bearingRef,
    pitchRef,
    smoothBearingRef,
    smoothPitchRef,
    smoothZoomRef,
    smoothCenterRef,
    replayBaseZoomRef,
    prevAvoidOffsetRef,
    autoCameraMoveRef,
    setBearing,
    setPitch,
  ]);
}
