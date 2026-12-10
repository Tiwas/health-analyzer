import { useEffect, useMemo, useRef, useState } from 'react';
import maplibregl from 'maplibre-gl';
import {
  Activity,
  Crosshair,
  Eye,
  GitCompare,
  LocateFixed,
  Mountain,
  Pause,
  Play,
  RotateCcw,
  SlidersHorizontal,
  Sparkles,
  X,
} from 'lucide-react';
import {
  Area,
  CartesianGrid,
  ComposedChart,
  Line,
  ReferenceArea,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { api } from '../api/client';
import {
  useTerrainFollowCamera,
  type ActiveUnitPosition,
  type AvoidOffset,
} from '../hooks/useTerrainFollowCamera';
import { useTrackReplay } from '../hooks/useTrackReplay';
import { formatStructuredMessage, hasOwnKey, LOCALES, useI18n } from '../i18n';
import type { ActivityDetail, ActivitySummary, PlannedRoute, TrackPoint } from '../types/garmin';
import { formatDateTime, formatDistance, formatDuration, formatPace, formatSpeedKmh } from '../utils/format';
import { buildMapStyle, MAP_LAYERS, type MapLayerKey } from '../utils/mapStyles';
import {
  buildElapsedTimeline,
  computeCrossTrackDeviations,
  computeInitialTrackOffsetSec,
  coordsToTrackPoints,
  findNearestPointOnTrack,
  formatSignedOffset,
  interpolateTrackAtTime,
  OVERLAY_PALETTE,
  type ComparableTrack,
  type InitialTrackOffset,
} from '../utils/trackComparison';

interface RouteViewer3DProps {
  activities: ActivitySummary[];
  selectedActivityId: number | null;
  onSelectActivityId: (id: number) => void;
  privacyMode: boolean | null;
}

type ColorBy = 'speed' | 'hr' | 'elevation' | 'grade' | 'track' | 'deviation';
type PositionMode = 'none' | 'filter' | 'snap_trail' | 'snap_bicycle' | 'snap_road';
type WaypointCategory = 'start' | 'end' | 'named' | 'dog' | 'point';

const WPT_STYLES: Record<WaypointCategory, { color: string; radius: number }> = {
  start: { color: '#22c55e', radius: 6.5 },
  end: { color: '#ef4444', radius: 6.5 },
  named: { color: '#38bdf8', radius: 6.0 },
  dog: { color: '#f97316', radius: 6.5 },
  point: { color: '#eab308', radius: 3.8 },
};

const GENERIC_WPT_NAMES = new Set([
  '',
  'veipunkt',
  'waypoint',
  'point',
  'track point',
  'trackpoint',
  'wpt',
]);

function classifyWaypoint(wpt: { name: string; symbol: string }): WaypointCategory {
  const lower = (wpt.name || '').trim().toLowerCase();
  if (wpt.symbol === 'dog' || /dog|hund|stand|los|bjeff|bark|treed/.test(lower)) {
    return 'dog';
  }
  if (wpt.symbol === 'trackpoint' || GENERIC_WPT_NAMES.has(lower)) {
    return 'point';
  }
  return 'named';
}

function interpolateColor(ratio: number): string {
  const t = Math.max(0, Math.min(1, ratio));
  if (t < 0.33) {
    // Blue -> Green
    const k = t / 0.33;
    return `rgb(${Math.round(56 * (1 - k) + 34 * k)}, ${Math.round(189 * (1 - k) + 197 * k)}, ${Math.round(248 * (1 - k) + 94 * k)})`;
  }
  if (t < 0.66) {
    // Green -> Amber
    const k = (t - 0.33) / 0.33;
    return `rgb(${Math.round(34 * (1 - k) + 250 * k)}, ${Math.round(197 * (1 - k) + 204 * k)}, ${Math.round(94 * (1 - k) + 21 * k)})`;
  }
  // Amber -> Red
  const k = (t - 0.66) / 0.34;
  return `rgb(${Math.round(250 * (1 - k) + 239 * k)}, ${Math.round(204 * (1 - k) + 68 * k)}, ${Math.round(21 * (1 - k) + 68 * k)})`;
}

function simplifyTrackPoints(points: TrackPoint[], maxPoints = 1800): TrackPoint[] {
  if (points.length <= maxPoints) return points;
  const out: TrackPoint[] = [];
  const step = (points.length - 1) / (maxPoints - 1);
  let lastIdx = -1;
  for (let i = 0; i < maxPoints; i++) {
    const idx = Math.min(points.length - 1, Math.round(i * step));
    if (idx !== lastIdx) {
      out.push(points[idx]);
      lastIdx = idx;
    }
  }
  return out;
}

const NEUTRAL_SEGMENT_COLOR = '#64748b';

function metricForColorBy(p: TrackPoint, colorBy: ColorBy): number | null {
  if (colorBy === 'speed') return p.speed_mps !== null && p.speed_mps !== undefined ? p.speed_mps * 3.6 : null;
  if (colorBy === 'hr') return p.hr ?? null;
  if (colorBy === 'elevation') return p.ele_corrected ?? p.ele_raw ?? null;
  if (colorBy === 'grade') return p.grade_pct ?? null;
  return null;
}

function approxBoundsSpanKm(bounds: maplibregl.LngLatBounds): number {
  const sw = bounds.getSouthWest();
  const ne = bounds.getNorthEast();
  const midLatRad = (((sw.lat + ne.lat) / 2) * Math.PI) / 180;
  const dLatKm = (ne.lat - sw.lat) * 111.32;
  const dLonKm = (ne.lng - sw.lng) * 111.32 * Math.cos(midLatRad);
  return Math.hypot(dLatKm, dLonKm);
}

function computeMinMax(values: number[]): { min: number; max: number } {
  let min = values[0];
  let max = values[0];
  for (let i = 1; i < values.length; i++) {
    if (values[i] < min) min = values[i];
    if (values[i] > max) max = values[i];
  }
  return { min, max };
}

function buildColoredSegmentsGeoJson(
  points: TrackPoint[],
  colorBy: ColorBy,
  fixedColor: string,
  deviationValues?: number[] | null,
  corridorM = 15,
) {
  if (points.length < 2) return { type: 'FeatureCollection' as const, features: [] };

  if (colorBy === 'deviation' && deviationValues && deviationValues.length === points.length) {
    const step = points.length > 1800 ? Math.ceil(points.length / 1800) : 1;
    const sampledPts: TrackPoint[] = [];
    const sampledDevs: number[] = [];
    for (let i = 0; i < points.length; i += step) {
      sampledPts.push(points[i]);
      sampledDevs.push(deviationValues[i]);
    }
    if (sampledPts[sampledPts.length - 1] !== points[points.length - 1]) {
      sampledPts.push(points[points.length - 1]);
      sampledDevs.push(deviationValues[points.length - 1]);
    }
    const devBucket = (d: number) => (d <= corridorM ? 0 : d <= corridorM * 2 ? 1 : 2);
    const devColor = (b: number) => (b === 0 ? '#22c55e' : b === 1 ? '#facc15' : '#ef4444');
    const features: {
      type: 'Feature';
      properties: { color: string };
      geometry: { type: 'LineString'; coordinates: [number, number][] };
    }[] = [];
    let curBucket = devBucket(sampledDevs[0]);
    let curCoords: [number, number][] = [
      [sampledPts[0].lon, sampledPts[0].lat],
      [sampledPts[1].lon, sampledPts[1].lat],
    ];
    for (let i = 1; i < sampledPts.length - 1; i++) {
      const b = devBucket(sampledDevs[i]);
      const nextCoord: [number, number] = [sampledPts[i + 1].lon, sampledPts[i + 1].lat];
      if (b === curBucket) {
        curCoords.push(nextCoord);
      } else {
        features.push({
          type: 'Feature',
          properties: { color: devColor(curBucket) },
          geometry: { type: 'LineString', coordinates: curCoords },
        });
        curBucket = b;
        curCoords = [[sampledPts[i].lon, sampledPts[i].lat], nextCoord];
      }
    }
    features.push({
      type: 'Feature',
      properties: { color: devColor(curBucket) },
      geometry: { type: 'LineString', coordinates: curCoords },
    });
    return { type: 'FeatureCollection' as const, features };
  }

  const simplified = simplifyTrackPoints(points, 1800);
  if (colorBy === 'track' || colorBy === 'deviation') {
    return {
      type: 'FeatureCollection' as const,
      features: [
        {
          type: 'Feature' as const,
          properties: { color: fixedColor },
          geometry: {
            type: 'LineString' as const,
            coordinates: simplified.map((p) => [p.lon, p.lat]),
          },
        },
      ],
    };
  }

  const vals = simplified.map((p) => metricForColorBy(p, colorBy));
  const validVals = vals.filter((v): v is number => v !== null && Number.isFinite(v));
  if (!validVals.length) {
    return {
      type: 'FeatureCollection' as const,
      features: [
        {
          type: 'Feature' as const,
          properties: { color: NEUTRAL_SEGMENT_COLOR },
          geometry: {
            type: 'LineString' as const,
            coordinates: simplified.map((p) => [p.lon, p.lat]),
          },
        },
      ],
    };
  }
  const { min: minV, max: maxV } = computeMinMax(validVals);
  const span = Math.max(maxV - minV, 0.001);

  // Quantize into 24 discrete color buckets (bucket -1 = missing telemetry -> neutral gray)
  const BUCKETS = 24;
  const bucketFor = (v: number | null) =>
    v !== null && Number.isFinite(v) ? Math.round(((v - minV) / span) * BUCKETS) : -1;
  const colorFor = (b: number) => (b < 0 ? NEUTRAL_SEGMENT_COLOR : interpolateColor(b / BUCKETS));

  const features: {
    type: 'Feature';
    properties: { color: string };
    geometry: { type: 'LineString'; coordinates: [number, number][] };
  }[] = [];

  let curBucket = bucketFor(vals[0]);
  let curCoords: [number, number][] = [
    [simplified[0].lon, simplified[0].lat],
    [simplified[1].lon, simplified[1].lat],
  ];

  for (let i = 1; i < simplified.length - 1; i++) {
    const bucket = bucketFor(vals[i]);
    const nextCoord: [number, number] = [simplified[i + 1].lon, simplified[i + 1].lat];
    if (bucket === curBucket) {
      curCoords.push(nextCoord);
    } else {
      features.push({
        type: 'Feature',
        properties: { color: colorFor(curBucket) },
        geometry: { type: 'LineString', coordinates: curCoords },
      });
      curBucket = bucket;
      curCoords = [[simplified[i].lon, simplified[i].lat], nextCoord];
    }
  }
  features.push({
    type: 'Feature',
    properties: { color: colorFor(curBucket) },
    geometry: { type: 'LineString', coordinates: curCoords },
  });

  return { type: 'FeatureCollection' as const, features };
}

export function RouteViewer3D({
  activities,
  selectedActivityId,
  onSelectActivityId,
  privacyMode,
}: RouteViewer3DProps) {
  const { t, locale, fmt } = useI18n();
  const gpsActivities = useMemo(() => activities.filter((a) => a.has_gps), [activities]);
  const activeId = selectedActivityId ?? gpsActivities[0]?.id ?? null;

  const [detail, setDetail] = useState<ActivityDetail | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [layerKey, setLayerKey] = useState<MapLayerKey>('kartverket_topo');
  const [is3D, setIs3D] = useState(true);
  const [exaggeration, setExaggeration] = useState(1.3);
  const [pitch, setPitch] = useState(52);
  const [bearing, setBearing] = useState(-15);
  const [colorBy, setColorBy] = useState<ColorBy>('speed');
  const [useSnapped, setUseSnapped] = useState(true);
  const [showRawGhost, setShowRawGhost] = useState(true);
  const [hiddenTracks, setHiddenTracks] = useState<Record<number, boolean>>({});
  const [hiddenWptCats, setHiddenWptCats] = useState<Partial<Record<WaypointCategory, boolean>>>({});

  // Track comparison, reference overlay, deviation & time-offset state
  const [plannedRoutes, setPlannedRoutes] = useState<PlannedRoute[]>([]);
  const [plannedRoutesError, setPlannedRoutesError] = useState<string | null>(null);
  const [plannedRouteTracks, setPlannedRouteTracks] = useState<
    Record<string, { id: number; name: string; coordinates: number[][] }>
  >({});
  const [referenceSpec, setReferenceSpec] = useState<string>('');
  const [overlayActivityIds, setOverlayActivityIds] = useState<number[]>([]);
  const [overlayDetails, setOverlayDetails] = useState<Record<string, ActivityDetail>>({});
  const [failedExternalLoads, setFailedExternalLoads] = useState<
    Record<string, { name: string; error: string }>
  >({});
  const [compareRetryTick, setCompareRetryTick] = useState(0);
  const [hiddenOverlayKeys, setHiddenOverlayKeys] = useState<Record<string, boolean>>({});
  const [corridorM, setCorridorM] = useState<number>(15);
  const [manualShifts, setManualShifts] = useState<Record<string, number>>({});
  const [selectedAlignKey, setSelectedAlignKey] = useState<string | null>(null);
  const baseOffsetsRef = useRef<Record<string, InitialTrackOffset>>({});
  const overlayDetailsRef = useRef(overlayDetails);
  overlayDetailsRef.current = overlayDetails;
  const plannedRouteTracksRef = useRef(plannedRouteTracks);
  plannedRouteTracksRef.current = plannedRouteTracks;
  const failedExternalLoadsRef = useRef(failedExternalLoads);
  failedExternalLoadsRef.current = failedExternalLoads;
  const gpsActivitiesRef = useRef(gpsActivities);
  gpsActivitiesRef.current = gpsActivities;
  const plannedRoutesRef = useRef(plannedRoutes);
  plannedRoutesRef.current = plannedRoutes;
  const privacyCacheKey = privacyMode === null ? 'default' : privacyMode ? '1' : '0';
  // Current privacy mode / activity, read by async loaders so a late response never applies to a newer selection
  const privacyModeRef = useRef(privacyMode);
  privacyModeRef.current = privacyMode;
  const activeIdRef = useRef(activeId);
  activeIdRef.current = activeId;
  // Overlay activity fetches still in flight, keyed like overlayDetails, so quick successive adds never refetch them
  const overlayInFlightRef = useRef<Set<string>>(new Set());
  const neededExternalKeysRef = useRef<Set<string>>(new Set());

  // Correction controls
  const [correctEle, setCorrectEle] = useState(true);
  const [posMode, setPosMode] = useState<PositionMode>('filter');
  const [corrBusy, setCorrBusy] = useState(false);
  const [corrStatus, setCorrStatus] = useState<string | null>(null);

  // Replay & interactive chart selection
  const [hoverIdx, setHoverIdx] = useState<number>(0);
  const [playing, setPlaying] = useState(false);
  const [followCamera, setFollowCamera] = useState(true);
  const [replaySpeed, setReplaySpeed] = useState<number>(1);
  const [segStart, setSegStart] = useState<number>(0);
  const [segEnd, setSegEnd] = useState<number>(0);
  const [segStats, setSegStats] = useState<{
    distance_m: number;
    elevation_gain_m: number;
    elevation_loss_m: number;
    avg_speed_mps: number;
    max_speed_mps: number;
    avg_hr: number | null;
  } | null>(null);

  const mapContainerRef = useRef<HTMLDivElement | null>(null);
  const mapRef = useRef<maplibregl.Map | null>(null);
  const cursorMarkerRef = useRef<maplibregl.Marker | null>(null);
  const labelMarkersRef = useRef<maplibregl.Marker[]>([]);
  const popupRef = useRef<maplibregl.Popup | null>(null);
  const styleReadyRef = useRef(false);
  const [styleTick, setStyleTick] = useState(0);
  const prevStyleCfgRef = useRef<{ layerKey: MapLayerKey; is3D: boolean }>({ layerKey, is3D });
  const latestBoundsRef = useRef<maplibregl.LngLatBounds | null>(null);
  const lastFittedKeyRef = useRef<string | null>(null);
  const hasFittedOnceRef = useRef(false);
  const manual3DRef = useRef(false);
  const lastAuto2DActivityRef = useRef<number | null>(null);
  const pitchRef = useRef(pitch);
  pitchRef.current = pitch;
  const desiredPitchRef = useRef(pitch);
  const bearingRef = useRef(bearing);
  bearingRef.current = bearing;
  const smoothBearingRef = useRef<number | null>(null);
  const smoothPitchRef = useRef<number | null>(null);
  const smoothZoomRef = useRef<number | null>(null);
  const smoothCenterRef = useRef<[number, number] | null>(null);
  const replayBaseZoomRef = useRef<number | null>(null);
  const parallelMarkersRef = useRef<
    Map<
      string,
      {
        marker: maplibregl.Marker;
        el: HTMLDivElement;
        dotEl: HTMLSpanElement;
        labelEl: HTMLSpanElement;
      }
    >
  >(new Map());
  const comparableTracksRef = useRef<ComparableTrack[]>([]);
  const refTimeSecRef = useRef<number>(0);
  const primaryTrackKeyRef = useRef<string | null>(null);
  const offsetAnchorKeyRef = useRef<string | null>(null);
  const autoCameraMoveRef = useRef(false);
  const scrubFollowRef = useRef(false);
  const prevAvoidOffsetRef = useRef<AvoidOffset>({ bearingOffset: 0, zoomDelta: 0, pitch: 52 });
  const playingRef = useRef(playing);
  playingRef.current = playing;
  const is3DRef = useRef(is3D);
  is3DRef.current = is3D;

  const detailReqSeqRef = useRef(0);
  // Privacy mode the currently shown detail was fetched with (undefined = nothing loaded yet)
  const detailPrivacyModeRef = useRef<boolean | null | undefined>(undefined);

  // Always fetches with the *current* privacy mode, and applies the result only if it is still the newest
  // request and neither the selected activity nor the privacy mode changed while it was in flight.
  const loadDetail = async (id: number) => {
    // An activity that is no longer selected (e.g. a correction finishing after the user switched) must not
    // take a sequence number, or it would invalidate the pending load of the newly selected activity.
    if (activeIdRef.current !== id) return;
    const reqSeq = ++detailReqSeqRef.current;
    const mode = privacyModeRef.current;
    const isCurrent = () =>
      detailReqSeqRef.current === reqSeq && activeIdRef.current === id && privacyModeRef.current === mode;
    try {
      const d = await api.getActivity(id, mode);
      if (!isCurrent()) return;
      detailPrivacyModeRef.current = mode;
      setDetail(d);
      setDetailError(null);
      setHiddenTracks({});
      setHoverIdx(0);
      setPlaying(false);
      const primaryPts = d.tracks[0]?.snapped_points || d.tracks[0]?.points || [];
      setSegStart(0);
      setSegEnd(Math.max(0, primaryPts.length - 1));
      setSegStats(null);
    } catch (e) {
      if (!isCurrent()) return;
      setDetailError((e as Error).message || String(e));
    }
  };

  useEffect(() => {
    // Fail closed: a track fetched under another privacy mode is dropped at once instead of lingering
    // on screen until (or, if the request fails, after) the newly masked response arrives.
    if (detailPrivacyModeRef.current !== undefined && detailPrivacyModeRef.current !== privacyMode) {
      detailPrivacyModeRef.current = undefined;
      setDetail(null);
    }
    setDetailError(null);
    if (!activeId) return;
    void loadDetail(activeId);
    return () => {
      detailReqSeqRef.current += 1;
    };
  }, [activeId, privacyMode]);

  // Load saved planned routes once for reference-track dropdown
  useEffect(() => {
    let alive = true;
    api
      .listPlannedRoutes()
      .then((list) => {
        if (alive) {
          setPlannedRoutes(list);
          setPlannedRoutesError(null);
        }
      })
      .catch((e: unknown) => {
        if (alive) {
          setPlannedRoutesError((e as Error)?.message || String(e));
        }
      });
    return () => {
      alive = false;
    };
  }, []);

  // Reset per-activity reference selection if it pointed to an internal track or matches the newly selected primary activity
  useEffect(() => {
    setReferenceSpec((prev) =>
      prev.startsWith('track:') || (activeId != null && prev === `act:${activeId}`) ? '' : prev,
    );
    setSelectedAlignKey(null);
  }, [activeId]);

  // Load overlay & reference activities (always honoring privacyMode)
  const neededExternalActivityIds = useMemo(() => {
    const ids = new Set<number>(overlayActivityIds);
    if (referenceSpec.startsWith('act:')) {
      const refActId = Number(referenceSpec.slice(4));
      if (Number.isFinite(refActId) && refActId > 0) ids.add(refActId);
    }
    if (activeId) ids.delete(activeId);
    return Array.from(ids);
  }, [overlayActivityIds, referenceSpec, activeId]);

  // Clear cached overlay, planned-route & failure state immediately when privacyMode changes so unmasked coords can never linger
  useEffect(() => {
    overlayDetailsRef.current = {};
    plannedRouteTracksRef.current = {};
    failedExternalLoadsRef.current = {};
    setOverlayDetails({});
    setPlannedRouteTracks({});
    setFailedExternalLoads({});
  }, [privacyCacheKey]);

  // Fetch selected planned route reference track via the privacy-aware /track endpoint
  const selectedPlanRefId = useMemo(() => {
    if (!referenceSpec.startsWith('plan:')) return null;
    const planId = Number(referenceSpec.slice(5));
    return Number.isFinite(planId) && planId > 0 ? planId : null;
  }, [referenceSpec]);

  useEffect(() => {
    let cancelled = false;
    const expectedKey = selectedPlanRefId !== null ? `${privacyCacheKey}:plan:${selectedPlanRefId}` : null;

    // Prune stale planned-route track entries and stale plan failure entries
    setPlannedRouteTracks((prev) => {
      const next: Record<string, { id: number; name: string; coordinates: number[][] }> = {};
      let changed = false;
      for (const k of Object.keys(prev)) {
        if (expectedKey && k === expectedKey) {
          next[k] = prev[k];
        } else {
          changed = true;
        }
      }
      if (!changed) return prev;
      plannedRouteTracksRef.current = next;
      return next;
    });
    setFailedExternalLoads((prev) => {
      const next: Record<string, { name: string; error: string }> = {};
      let changed = false;
      for (const k of Object.keys(prev)) {
        const isPlanKey = k.includes(':plan:');
        if (!isPlanKey || (expectedKey && k === expectedKey)) {
          next[k] = prev[k];
        } else {
          changed = true;
        }
      }
      if (!changed) return prev;
      failedExternalLoadsRef.current = next;
      return next;
    });

    if (selectedPlanRefId === null || !expectedKey) return;
    if (
      hasOwnKey(plannedRouteTracksRef.current, expectedKey) ||
      hasOwnKey(failedExternalLoadsRef.current, expectedKey)
    ) {
      return;
    }

    const planIdToFetch = selectedPlanRefId;
    api
      .getPlannedRouteTrack(planIdToFetch, privacyMode)
      .then((track) => {
        if (cancelled) return;
        const nextTracks = { [expectedKey]: track };
        plannedRouteTracksRef.current = nextTracks;
        setPlannedRouteTracks(nextTracks);
        if (hasOwnKey(failedExternalLoadsRef.current, expectedKey)) {
          setFailedExternalLoads((prev) => {
            if (!hasOwnKey(prev, expectedKey)) return prev;
            const copy = { ...prev };
            delete copy[expectedKey];
            failedExternalLoadsRef.current = copy;
            return copy;
          });
        }
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        const name = plannedRoutesRef.current.find((r) => r.id === planIdToFetch)?.name ?? `#${planIdToFetch}`;
        const error = (err as Error)?.message || String(err);
        setFailedExternalLoads((prev) => {
          const next = { ...prev, [expectedKey]: { name, error } };
          failedExternalLoadsRef.current = next;
          return next;
        });
      });

    return () => {
      cancelled = true;
    };
  }, [selectedPlanRefId, privacyMode, privacyCacheKey, compareRetryTick]);

  useEffect(() => {
    const prefix = `${privacyCacheKey}:`;
    const neededKeys = new Set(neededExternalActivityIds.map((id) => `${prefix}${id}`));
    neededExternalKeysRef.current = neededKeys;

    // Prune cached activities and activity failure entries that are no longer needed
    setOverlayDetails((prev) => {
      const next: Record<string, ActivityDetail> = {};
      let changed = false;
      for (const k of Object.keys(prev)) {
        if (neededKeys.has(k)) {
          next[k] = prev[k];
        } else {
          changed = true;
        }
      }
      if (!changed) return prev;
      overlayDetailsRef.current = next;
      return next;
    });
    setFailedExternalLoads((prev) => {
      const next: Record<string, { name: string; error: string }> = {};
      let changed = false;
      for (const k of Object.keys(prev)) {
        const isPlanKey = k.includes(':plan:');
        if (isPlanKey || neededKeys.has(k)) {
          next[k] = prev[k];
        } else {
          changed = true;
        }
      }
      if (!changed) return prev;
      failedExternalLoadsRef.current = next;
      return next;
    });

    const missingIds = neededExternalActivityIds.filter((id) => {
      const cacheKey = `${prefix}${id}`;
      return (
        !hasOwnKey(overlayDetailsRef.current, cacheKey) &&
        !hasOwnKey(failedExternalLoadsRef.current, cacheKey) &&
        !overlayInFlightRef.current.has(cacheKey)
      );
    });
    if (missingIds.length === 0) return;
    for (const id of missingIds) overlayInFlightRef.current.add(`${prefix}${id}`);

    // Not cancelled on re-run: a request still in flight when another overlay is added keeps going and is
    // stored if its key is still needed. Keys carry the privacy prefix, so after a privacy toggle (which
    // empties the needed set for the old prefix) a late response from the old mode is always discarded.
    Promise.allSettled(
      missingIds.map(async (id) => {
        const d = await api.getActivity(id, privacyMode);
        return [id, d] as const;
      }),
    ).then((results) => {
      for (const id of missingIds) overlayInFlightRef.current.delete(`${prefix}${id}`);
      const stillNeeded = neededExternalKeysRef.current;
      const fetched: [number, ActivityDetail][] = [];
      const failed: [number, string][] = [];
      results.forEach((r, idx) => {
        if (r.status === 'fulfilled') {
          fetched.push([r.value[0], r.value[1]]);
        } else {
          const reason = r.reason;
          failed.push([missingIds[idx], (reason as Error)?.message || String(reason)]);
        }
      });

      if (fetched.length > 0) {
        setOverlayDetails((prev) => {
          const next: Record<string, ActivityDetail> = {};
          for (const k of Object.keys(prev)) {
            if (stillNeeded.has(k)) next[k] = prev[k];
          }
          for (const [id, d] of fetched) {
            const key = `${prefix}${id}`;
            if (stillNeeded.has(key)) next[key] = d;
          }
          overlayDetailsRef.current = next;
          return next;
        });
      }

      if (failed.length > 0 || fetched.length > 0) {
        setFailedExternalLoads((prev) => {
          let changed = false;
          const next = { ...prev };
          for (const [id] of fetched) {
            const key = `${prefix}${id}`;
            if (hasOwnKey(next, key)) {
              delete next[key];
              changed = true;
            }
          }
          for (const [id, error] of failed) {
            const key = `${prefix}${id}`;
            if (stillNeeded.has(key)) {
              const name = gpsActivitiesRef.current.find((a) => a.id === id)?.name ?? `#${id}`;
              next[key] = { name, error };
              changed = true;
            }
          }
          if (!changed) return prev;
          failedExternalLoadsRef.current = next;
          return next;
        });
      }
    });
  }, [neededExternalActivityIds, privacyMode, privacyCacheKey, compareRetryTick]);

  const primaryTrack = detail?.tracks.find((trk) => !hiddenTracks[trk.id]) ?? detail?.tracks[0];
  const primaryTrackIdx = Math.max(
    0,
    detail?.tracks.findIndex((trk) => trk.id === primaryTrack?.id) ?? 0,
  );
  const primaryPoints = useMemo(() => {
    if (!primaryTrack) return [];
    return useSnapped && primaryTrack.snapped_points
      ? primaryTrack.snapped_points
      : primaryTrack.points;
  }, [primaryTrack, useSnapped]);

  // Unified list of comparable tracks (current activity tracks + external reference + added overlays)
  const { comparableTracks, comparisonChipTracks, referenceTrack, primaryTrackKey } = useMemo(() => {
    const list: ComparableTrack[] = [];
    const chipList: { track: ComparableTrack; isHidden: boolean }[] = [];
    let refTrack: ComparableTrack | null = null;
    let primKey: string | null = null;

    if (detail) {
      for (const trk of detail.tracks) {
        if (hiddenTracks[trk.id]) continue;
        const pts = (useSnapped && trk.snapped_points ? trk.snapped_points : trk.points).filter(
          (p) => Number.isFinite(p.lon) && Number.isFinite(p.lat),
        );
        if (pts.length === 0) continue;
        const timeline = buildElapsedTimeline(pts);
        const key = `act-${detail.id}-trk-${trk.id}`;
        const item: ComparableTrack = {
          key,
          label: trk.track_name,
          color: trk.color,
          role: trk.track_role,
          points: pts,
          elapsedSec: timeline.elapsedSec,
          startEpochMs: timeline.startEpochMs,
          durationSec: timeline.durationSec,
          timeSource: timeline.timeSource,
          sourceKind: 'primary',
          activityId: detail.id,
        };
        if (primaryTrack && trk.id === primaryTrack.id) primKey = key;
        if (referenceSpec === `track:${trk.id}`) refTrack = item;
        list.push(item);
        chipList.push({ track: item, isHidden: false });
      }
    }

    // External reference track (another logged activity or saved planned route)
    let refExternalActId: number | null = null;
    let refExternalTrkId: number | null = null;
    if (referenceSpec.startsWith('act:')) {
      const refActId = Number(referenceSpec.slice(4));
      const refCacheKey = `${privacyCacheKey}:${refActId}`;
      const refAct =
        refActId !== detail?.id && hasOwnKey(overlayDetails, refCacheKey)
          ? overlayDetails[refCacheKey]
          : undefined;
      if (refAct && refAct.tracks.length > 0) {
        const refTrk = refAct.tracks[0];
        const pts = (useSnapped && refTrk.snapped_points ? refTrk.snapped_points : refTrk.points).filter(
          (p) => Number.isFinite(p.lon) && Number.isFinite(p.lat),
        );
        if (pts.length > 0) {
          const timeline = buildElapsedTimeline(pts);
          const item: ComparableTrack = {
            key: `act-${refAct.id}-trk-${refTrk.id}`,
            label: refAct.tracks.length > 1 ? `${refAct.name} · ${refTrk.track_name}` : `${refAct.name}`,
            color: '#facc15',
            role: 'reference',
            points: pts,
            elapsedSec: timeline.elapsedSec,
            startEpochMs: timeline.startEpochMs,
            durationSec: timeline.durationSec,
            timeSource: timeline.timeSource,
            sourceKind: 'overlay_activity',
            activityId: refAct.id,
          };
          refTrack = item;
          refExternalActId = refAct.id;
          refExternalTrkId = refTrk.id;
          list.push(item);
          chipList.push({ track: item, isHidden: false });
        }
      }
    } else if (referenceSpec.startsWith('plan:')) {
      const planId = Number(referenceSpec.slice(5));
      const planCacheKey = `${privacyCacheKey}:plan:${planId}`;
      const planTrack = hasOwnKey(plannedRouteTracks, planCacheKey) ? plannedRouteTracks[planCacheKey] : undefined;
      if (planTrack && planTrack.coordinates.length >= 2) {
        const pts = coordsToTrackPoints(planTrack.coordinates);
        if (pts.length >= 2) {
          const timeline = buildElapsedTimeline(pts);
          const item: ComparableTrack = {
            key: `ref-plan-${planTrack.id}`,
            label: planTrack.name,
            color: '#facc15',
            role: 'reference',
            points: pts,
            elapsedSec: timeline.elapsedSec,
            startEpochMs: null,
            durationSec: timeline.durationSec,
            timeSource: timeline.timeSource,
            sourceKind: 'planned_route',
          };
          refTrack = item;
          list.push(item);
          chipList.push({ track: item, isHidden: false });
        }
      }
    }

    // Additional comparison overlay activities (skip only the specific track already shown as reference)
    let colorIdx = 0;
    for (const ovId of overlayActivityIds) {
      if (ovId === detail?.id) continue;
      const ovCacheKey = `${privacyCacheKey}:${ovId}`;
      const ovAct = hasOwnKey(overlayDetails, ovCacheKey) ? overlayDetails[ovCacheKey] : undefined;
      if (!ovAct) continue;
      for (const trk of ovAct.tracks) {
        if (ovId === refExternalActId && trk.id === refExternalTrkId) continue;
        const key = `act-${ovAct.id}-trk-${trk.id}`;
        const color = OVERLAY_PALETTE[colorIdx % OVERLAY_PALETTE.length];
        colorIdx += 1;
        const pts = (useSnapped && trk.snapped_points ? trk.snapped_points : trk.points).filter(
          (p) => Number.isFinite(p.lon) && Number.isFinite(p.lat),
        );
        if (pts.length === 0) continue;
        const timeline = buildElapsedTimeline(pts);
        const label = ovAct.tracks.length > 1 ? `${ovAct.name} · ${trk.track_name}` : ovAct.name;
        const item: ComparableTrack = {
          key,
          label,
          color,
          role: 'overlay',
          points: pts,
          elapsedSec: timeline.elapsedSec,
          startEpochMs: timeline.startEpochMs,
          durationSec: timeline.durationSec,
          timeSource: timeline.timeSource,
          sourceKind: 'overlay_activity',
          activityId: ovAct.id,
        };
        const isHidden = Boolean(hiddenOverlayKeys[key]);
        chipList.push({ track: item, isHidden });
        if (!isHidden) {
          list.push(item);
        }
      }
    }

    return {
      comparableTracks: list,
      comparisonChipTracks: chipList,
      referenceTrack: refTrack,
      primaryTrackKey: primKey,
    };
  }, [
    detail,
    hiddenTracks,
    useSnapped,
    primaryTrack,
    referenceSpec,
    overlayDetails,
    privacyCacheKey,
    plannedRouteTracks,
    overlayActivityIds,
    hiddenOverlayKeys,
  ]);

  // Anchor track for relative time offsets (explicit reference track if set, otherwise primary track)
  const offsetAnchorTrack = useMemo(
    () => referenceTrack ?? comparableTracks.find((trk) => trk.key === primaryTrackKey) ?? comparableTracks[0] ?? null,
    [referenceTrack, comparableTracks, primaryTrackKey],
  );

  // Automatic UTC/session base offsets derived live from current track start timestamps (auto-updates on privacy toggles)
  const baseOffsets = useMemo(() => {
    const map: Record<string, InitialTrackOffset> = {};
    if (!offsetAnchorTrack) return map;
    for (const trk of comparableTracks) {
      map[trk.key] =
        trk.key === offsetAnchorTrack.key
          ? { offsetSec: 0, fromTimestamps: true, reason: 'timestamps' }
          : computeInitialTrackOffsetSec(trk, offsetAnchorTrack);
    }
    return map;
  }, [comparableTracks, offsetAnchorTrack]);
  baseOffsetsRef.current = baseOffsets;

  // Effective per-track offsets derived from anchor-independent shifts: base[k] + shift[k] - shift[anchor]
  const trackOffsets = useMemo(() => {
    const out: Record<string, number> = {};
    const anchorKey = offsetAnchorTrack?.key ?? null;
    const anchorShift = anchorKey && hasOwnKey(manualShifts, anchorKey) ? manualShifts[anchorKey] : 0;
    for (const trk of comparableTracks) {
      if (anchorKey && trk.key === anchorKey) {
        out[trk.key] = 0;
      } else {
        const base = hasOwnKey(baseOffsets, trk.key) ? baseOffsets[trk.key].offsetSec : 0;
        const shift = hasOwnKey(manualShifts, trk.key) ? manualShifts[trk.key] : 0;
        out[trk.key] = base + shift - anchorShift;
      }
    }
    return out;
  }, [comparableTracks, offsetAnchorTrack, baseOffsets, manualShifts]);

  // Deviation analysis of the selected subject track (or primary track) against the selected reference track
  const deviationSubjectTrack = useMemo(() => {
    if (!referenceTrack) return null;
    if (selectedAlignKey && selectedAlignKey !== referenceTrack.key) {
      const selected = comparableTracks.find((trk) => trk.key === selectedAlignKey);
      if (selected) return selected;
    }
    if (referenceTrack.key !== primaryTrackKey) {
      return comparableTracks.find((trk) => trk.key === primaryTrackKey) ?? null;
    }
    return comparableTracks.find((trk) => trk.key !== referenceTrack.key) ?? null;
  }, [referenceTrack, selectedAlignKey, comparableTracks, primaryTrackKey]);

  const deviationSummary = useMemo(() => {
    if (!referenceTrack || !deviationSubjectTrack) return null;
    return computeCrossTrackDeviations(deviationSubjectTrack.points, referenceTrack.points, corridorM);
  }, [referenceTrack, deviationSubjectTrack, corridorM]);

  const refActCacheKey =
    referenceSpec.startsWith('act:') && Number(referenceSpec.slice(4)) !== detail?.id
      ? `${privacyCacheKey}:${Number(referenceSpec.slice(4))}`
      : null;
  const refPlanCacheKey = selectedPlanRefId !== null ? `${privacyCacheKey}:plan:${selectedPlanRefId}` : null;

  const isReferenceLoading =
    (refActCacheKey !== null &&
      !hasOwnKey(overlayDetails, refActCacheKey) &&
      !hasOwnKey(failedExternalLoads, refActCacheKey)) ||
    (refPlanCacheKey !== null &&
      !hasOwnKey(plannedRouteTracks, refPlanCacheKey) &&
      !hasOwnKey(failedExternalLoads, refPlanCacheKey));

  const compareErrorText = useMemo(() => {
    const parts: string[] = [];
    if (plannedRoutesError) {
      parts.push(fmt(t.route3d.plannedRoutesLoadFailed, { error: plannedRoutesError }));
    }
    for (const entry of Object.values(failedExternalLoads)) {
      parts.push(fmt(t.route3d.compareTrackLoadFailed, { name: entry.name, error: entry.error }));
    }
    if (parts.length === 0) return null;
    return fmt(t.common.errorPrefix, { error: parts.join(' · ') });
  }, [plannedRoutesError, failedExternalLoads, fmt, t]);

  const getApproxOffsetHint = (info: InitialTrackOffset | undefined): string | null => {
    if (!info || info.fromTimestamps) return null;
    return info.reason === 'gap_exceeded'
      ? t.route3d.offsetApproxGapExceeded
      : t.route3d.offsetApproxEstimatedTime;
  };

  // Reset colorBy away from 'deviation' only when reference is cleared or finished loading without a valid deviation
  useEffect(() => {
    if ((!referenceSpec || (!isReferenceLoading && !deviationSummary)) && colorBy === 'deviation') {
      setColorBy('speed');
    }
  }, [referenceSpec, isReferenceLoading, deviationSummary, colorBy]);

  // Current global reference timeline time (in seconds) derived from primary track hoverIdx + offset
  const primaryComparable = useMemo(
    () => comparableTracks.find((trk) => trk.key === primaryTrackKey) ?? null,
    [comparableTracks, primaryTrackKey],
  );

  const refTimeSec = useMemo(() => {
    if (!primaryComparable || primaryComparable.elapsedSec.length === 0) return 0;
    const clampedIdx = Math.min(hoverIdx, primaryComparable.elapsedSec.length - 1);
    const tPrimary = primaryComparable.elapsedSec[clampedIdx] ?? 0;
    const primaryOffset = hasOwnKey(trackOffsets, primaryComparable.key) ? trackOffsets[primaryComparable.key] : 0;
    return tPrimary - primaryOffset;
  }, [primaryComparable, hoverIdx, trackOffsets]);

  // Compute live synchronized positions for all visible tracks at current refTimeSec
  const activeTrackStates = useMemo(() => {
    return comparableTracks
      .map((trk) => {
        const offset = hasOwnKey(trackOffsets, trk.key) ? trackOffsets[trk.key] : 0;
        const targetSec = refTimeSec + offset;
        const pos = interpolateTrackAtTime(trk, targetSec);
        if (!pos) return null;
        return {
          track: trk,
          offsetSec: offset,
          pos,
        };
      })
      .filter((x): x is { track: ComparableTrack; offsetSec: number; pos: NonNullable<ReturnType<typeof interpolateTrackAtTime>> } => x !== null);
  }, [comparableTracks, trackOffsets, refTimeSec]);

  const activeUnits: ActiveUnitPosition[] = useMemo(
    () =>
      activeTrackStates.map((s) => ({
        key: s.track.key,
        lon: s.pos.lon,
        lat: s.pos.lat,
        ele: s.pos.ele,
      })),
    [activeTrackStates],
  );

  comparableTracksRef.current = comparableTracks;
  refTimeSecRef.current = refTimeSec;
  primaryTrackKeyRef.current = primaryTrackKey;
  offsetAnchorKeyRef.current = offsetAnchorTrack?.key ?? null;

  useEffect(() => {
    setSegStart(0);
    setSegEnd(Math.max(0, primaryPoints.length - 1));
    setSegStats(null);
  }, [primaryTrack?.id, primaryPoints.length]);

  const fitToBounds = (
    bounds: maplibregl.LngLatBounds | null,
    immediate: boolean,
    overridePitch?: number,
    overrideBearing?: number,
  ) => {
    const map = mapRef.current;
    if (!map || !bounds || bounds.isEmpty()) return;
    map.resize();
    const targetPitch = overridePitch ?? pitchRef.current;
    const targetBearing = overrideBearing ?? bearingRef.current;
    // freezeElevation: MapLibre freezes the camera elevation for every animation on terrain, but only
    // releases it again (and re-clamps to the loaded DEM) for animations started with freezeElevation: true.
    // Without it the elevation from the first fit (often 0 m while DEM tiles are still loading) sticks.
    map.fitBounds(bounds, {
      padding: { top: 85, bottom: 60, left: 60, right: 60 },
      pitch: targetPitch,
      bearing: targetBearing,
      maxZoom: 17,
      duration: immediate ? 0 : 500,
      freezeElevation: true,
    });
  };

  // Initialize MapLibre instance
  useEffect(() => {
    if (!mapContainerRef.current) return;
    styleReadyRef.current = false;
    const map = new maplibregl.Map({
      container: mapContainerRef.current,
      style: buildMapStyle(layerKey, is3D),
      center: [10.65, 60.5],
      zoom: 11,
      pitch: is3D ? pitchRef.current : 0,
      bearing: bearingRef.current,
      maxPitch: 85,
      dragRotate: true,
      touchPitch: true,
      fadeDuration: 0,
      maxTileCacheSize: 80,
    });
    map.addControl(new maplibregl.NavigationControl({ visualizePitch: true }), 'bottom-right');
    map.on('style.load', () => {
      styleReadyRef.current = true;
      autoCameraMoveRef.current = true;
      try {
        map.setPitch(is3DRef.current ? desiredPitchRef.current : 0);
        map.setBearing(bearingRef.current);
      } finally {
        autoCameraMoveRef.current = false;
      }
      setStyleTick((n) => n + 1);
    });
    map.on('pitch', (e) => {
      if (!styleReadyRef.current || autoCameraMoveRef.current || !e.originalEvent) return;
      const p = Math.round(map.getPitch());
      pitchRef.current = p;
      desiredPitchRef.current = p;
      smoothPitchRef.current = p;
      setPitch((prev) => (prev === p ? prev : p));
    });
    map.on('rotate', (e) => {
      if (!styleReadyRef.current || autoCameraMoveRef.current || !e.originalEvent) return;
      const b = Math.round(map.getBearing());
      bearingRef.current = b;
      smoothBearingRef.current = b;
      setBearing((prev) => (prev === b ? prev : b));
    });
    map.on('zoom', (e) => {
      if (!styleReadyRef.current || autoCameraMoveRef.current || !e.originalEvent) return;
      replayBaseZoomRef.current = map.getZoom();
    });

    const popup = new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: 10 });
    popupRef.current = popup;

    const showWptPopup = (e: maplibregl.MapMouseEvent & { features?: maplibregl.MapGeoJSONFeature[] }) => {
      const feat = e.features?.[0];
      if (!feat || feat.geometry.type !== 'Point') return;
      const coords = feat.geometry.coordinates as [number, number];
      const props = feat.properties || {};
      const title = String(props.label || t.route3d.defaultWaypointLabel);
      const details: string[] = [];
      if (props.ele !== undefined && props.ele !== null && props.ele !== '') {
        details.push(`${Math.round(Number(props.ele))} ${t.common.meterUnit}`);
      }
      if (props.time) {
        details.push(String(props.time));
      }
      const esc = (s: string) =>
        s
          .replace(/&/g, '&amp;')
          .replace(/</g, '&lt;')
          .replace(/>/g, '&gt;')
          .replace(/"/g, '&quot;')
          .replace(/'/g, '&#39;');
      const rawColor = String(props.color || '#38bdf8');
      const safeColor = /^#[0-9a-fA-F]{3,8}$/.test(rawColor) ? rawColor : '#38bdf8';
      const html = `<div style="font-weight:700;color:${safeColor}">${esc(title)}</div>${
        details.length ? `<div style="color:#8b9bb0;margin-top:2px">${esc(details.join(' · '))}</div>` : ''
      }`;
      map.getCanvas().style.cursor = 'pointer';
      popup.setLngLat(coords).setHTML(html).addTo(map);
    };

    map.on('mouseenter', 'track-wpts-dots', showWptPopup);
    map.on('mousemove', 'track-wpts-dots', showWptPopup);
    map.on('click', 'track-wpts-dots', showWptPopup);
    map.on('mouseleave', 'track-wpts-dots', () => {
      map.getCanvas().style.cursor = '';
      popup.remove();
    });

    mapRef.current = map;

    const el = document.createElement('div');
    el.style.width = '14px';
    el.style.height = '14px';
    el.style.borderRadius = '50%';
    el.style.background = '#fff';
    el.style.border = '3px solid #22c55e';
    el.style.boxShadow = '0 0 12px rgba(34,197,94,0.85)';
    cursorMarkerRef.current = new maplibregl.Marker({
      element: el,
      opacityWhenCovered: 0.78,
    });

    return () => {
      styleReadyRef.current = false;
      popup.remove();
      popupRef.current = null;
      labelMarkersRef.current.forEach((m) => m.remove());
      labelMarkersRef.current = [];
      cursorMarkerRef.current?.remove();
      parallelMarkersRef.current.forEach((entry) => entry.marker.remove());
      parallelMarkersRef.current.clear();
      map.remove();
      mapRef.current = null;
    };
  }, []);

  // Update map style when basemap or 2D/3D toggles after mount
  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    const prev = prevStyleCfgRef.current;
    if (prev.layerKey === layerKey && prev.is3D === is3D) return;
    prevStyleCfgRef.current = { layerKey, is3D };
    styleReadyRef.current = false;
    map.setStyle(buildMapStyle(layerKey, is3D));
    if (!latestBoundsRef.current) {
      map.easeTo({ pitch: is3D ? 52 : 0, duration: 400, freezeElevation: true });
    }
  }, [layerKey, is3D]);

  // Keep terrain exaggeration synced when slider moves or style finishes loading
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !styleReadyRef.current) return;
    if (is3D) {
      map.setTerrain({ source: 'terrainDem', exaggeration });
    } else {
      map.setTerrain(null);
    }
  }, [exaggeration, is3D, styleTick]);

  // Draw tracks + waypoints whenever detail/style/options update
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !styleReadyRef.current) return;

    const isValidCoord = (lon: number, lat: number) =>
      Number.isFinite(lon) &&
      Number.isFinite(lat) &&
      lat >= -90 &&
      lat <= 90 &&
      lon >= -180 &&
      lon <= 180 &&
      !(Math.abs(lon) < 1e-6 && Math.abs(lat) < 1e-6);

    // Remove previous dynamic layers/sources
    const style = map.getStyle();
    if (style?.layers) {
      for (const l of style.layers) {
        if (l.id.startsWith('track-')) {
          map.removeLayer(l.id);
        }
      }
    }
    if (style?.sources) {
      for (const s of Object.keys(style.sources)) {
        if (s.startsWith('track-')) {
          map.removeSource(s);
        }
      }
    }

    popupRef.current?.remove();
    labelMarkersRef.current.forEach((m) => m.remove());
    labelMarkersRef.current = [];

    // No detail (e.g. dropped after a privacy toggle): leave the map without any track layers
    if (!detail) return;

    const bounds = new maplibregl.LngLatBounds();
    const fallbackBounds = new maplibregl.LngLatBounds();
    let hasCoord = false;
    let hasFallbackCoord = false;
    const wptFeatures: {
      type: 'Feature';
      properties: {
        category: WaypointCategory;
        color: string;
        radius: number;
        label: string;
        showLabel: boolean;
        ele: number | null;
        time: string;
      };
      geometry: { type: 'Point'; coordinates: [number, number] };
    }[] = [];

    detail.tracks.forEach((trk, idx) => {
      const pts = (useSnapped && trk.snapped_points ? trk.snapped_points : trk.points).filter((p) =>
        isValidCoord(p.lon, p.lat),
      );
      pts.forEach((p) => {
        fallbackBounds.extend([p.lon, p.lat]);
        hasFallbackCoord = true;
      });
      trk.waypoints.forEach((wpt) => {
        if (isValidCoord(wpt.lon, wpt.lat)) {
          fallbackBounds.extend([wpt.lon, wpt.lat]);
          hasFallbackCoord = true;
        }
      });

      if (hiddenTracks[trk.id]) return;

      pts.forEach((p) => {
        bounds.extend([p.lon, p.lat]);
        hasCoord = true;
      });

      // Raw ghost comparison line if snapped is active
      const rawPts = trk.points.filter((p) => isValidCoord(p.lon, p.lat));
      if (showRawGhost && useSnapped && trk.snapped_points && rawPts.length >= 2) {
        const ghostPts = simplifyTrackPoints(rawPts, 1800);
        const ghostId = `track-ghost-${trk.id}`;
        map.addSource(ghostId, {
          type: 'geojson',
          data: {
            type: 'Feature',
            properties: {},
            geometry: {
              type: 'LineString',
              coordinates: ghostPts.map((p) => [p.lon, p.lat]),
            },
          },
        });
        map.addLayer({
          id: ghostId,
          type: 'line',
          source: ghostId,
          paint: {
            'line-color': '#94a3b8',
            'line-width': 2,
            'line-dasharray': [2, 2],
            'line-opacity': 0.65,
          },
        });
      }

      if (pts.length >= 2) {
        const simplifiedCasing = simplifyTrackPoints(pts, 1800);
        const casingSrcId = `track-casing-src-${trk.id}`;
        map.addSource(casingSrcId, {
          type: 'geojson',
          data: {
            type: 'Feature',
            properties: {},
            geometry: {
              type: 'LineString',
              coordinates: simplifiedCasing.map((p) => [p.lon, p.lat]),
            },
          },
        });
        map.addLayer({
          id: `track-casing-${trk.id}`,
          type: 'line',
          source: casingSrcId,
          layout: { 'line-cap': 'round', 'line-join': 'round' },
          paint: {
            'line-color': '#0a0f14',
            'line-width': idx === 0 ? 8 : 6,
            'line-opacity': 0.72,
          },
        });

        const srcId = `track-src-${trk.id}`;
        const trkKey = `act-${detail.id}-trk-${trk.id}`;
        const isDevSubject = Boolean(deviationSummary && deviationSubjectTrack?.key === trkKey);
        const effectiveColorMode: ColorBy =
          colorBy === 'deviation'
            ? isDevSubject
              ? 'deviation'
              : 'track'
            : detail.tracks.length > 1 && idx > 0
              ? 'track'
              : colorBy;
        const devValues =
          isDevSubject && deviationSummary
            ? (useSnapped && trk.snapped_points ? trk.snapped_points : trk.points)
                .filter((p) => Number.isFinite(p.lon) && Number.isFinite(p.lat))
                .map((p, i) => ({ p, dev: deviationSummary.perPointDeviationM[i] }))
                .filter(({ p }) => isValidCoord(p.lon, p.lat))
                .map(({ dev }) => dev)
            : null;
        map.addSource(srcId, {
          type: 'geojson',
          data: buildColoredSegmentsGeoJson(pts, effectiveColorMode, trk.color, devValues, corridorM),
        });
        map.addLayer({
          id: `track-line-${trk.id}`,
          type: 'line',
          source: srcId,
          layout: { 'line-cap': 'round', 'line-join': 'round' },
          paint: {
            'line-color': ['get', 'color'],
            'line-width': idx === 0 ? 5 : 3.5,
            'line-opacity': 0.96,
          },
        });

        // Track Start & End markers
        const firstPt = pts[0];
        const lastPt = pts[pts.length - 1];
        if (!hiddenWptCats.start) {
          wptFeatures.push({
            type: 'Feature',
            properties: {
              category: 'start',
              color: WPT_STYLES.start.color,
              radius: WPT_STYLES.start.radius,
              label: detail.tracks.length > 1 ? `${trk.track_name}: ${t.route3d.wptStart}` : t.route3d.wptStart,
              showLabel: idx === 0,
              ele: firstPt.ele_corrected ?? firstPt.ele_raw,
              time: firstPt.time || '',
            },
            geometry: { type: 'Point', coordinates: [firstPt.lon, firstPt.lat] },
          });
        }
        if (!hiddenWptCats.end) {
          wptFeatures.push({
            type: 'Feature',
            properties: {
              category: 'end',
              color: WPT_STYLES.end.color,
              radius: WPT_STYLES.end.radius,
              label: detail.tracks.length > 1 ? `${trk.track_name}: ${t.route3d.wptEnd}` : t.route3d.wptEnd,
              showLabel: idx === 0,
              ele: lastPt.ele_corrected ?? lastPt.ele_raw,
              time: lastPt.time || '',
            },
            geometry: { type: 'Point', coordinates: [lastPt.lon, lastPt.lat] },
          });
        }
      }

      // Waypoints rendered as compact WebGL colored dots (never stacked DOM text pills)
      trk.waypoints.forEach((wpt) => {
        if (!isValidCoord(wpt.lon, wpt.lat)) return;
        bounds.extend([wpt.lon, wpt.lat]);
        hasCoord = true;
        const cat = classifyWaypoint(wpt);
        if (hiddenWptCats[cat]) return;
        const styleCfg = WPT_STYLES[cat];
        wptFeatures.push({
          type: 'Feature',
          properties: {
            category: cat,
            color: styleCfg.color,
            radius: styleCfg.radius,
            label: wpt.name || t.route3d.wptPoint,
            showLabel: cat !== 'point',
            ele: wpt.ele ?? null,
            time: wpt.time || '',
          },
          geometry: { type: 'Point', coordinates: [wpt.lon, wpt.lat] },
        });
      });
    });

    // Draw external reference track (dashed gold/white) and comparison overlay tracks
    for (const trk of comparableTracks) {
      if (trk.sourceKind === 'primary') continue;
      const isDevSubject = Boolean(colorBy === 'deviation' && deviationSummary && deviationSubjectTrack?.key === trk.key);
      const validPairs = trk.points
        .map((p, i) => ({ p, dev: isDevSubject && deviationSummary ? deviationSummary.perPointDeviationM[i] : 0 }))
        .filter(({ p }) => isValidCoord(p.lon, p.lat));
      const pts = validPairs.map(({ p }) => p);
      if (pts.length < 2) continue;
      pts.forEach((p) => {
        bounds.extend([p.lon, p.lat]);
        hasCoord = true;
      });
      const simplified = simplifyTrackPoints(pts, 1800);
      const isRef = referenceTrack?.key === trk.key;
      const safeId = trk.key.replace(/[^a-zA-Z0-9_-]/g, '_');
      const casingSrcId = `track-cmp-casing-src-${safeId}`;
      const lineSrcId = `track-cmp-src-${safeId}`;
      map.addSource(casingSrcId, {
        type: 'geojson',
        data: {
          type: 'Feature',
          properties: {},
          geometry: {
            type: 'LineString',
            coordinates: simplified.map((p) => [p.lon, p.lat]),
          },
        },
      });
      map.addLayer({
        id: `track-cmp-casing-${safeId}`,
        type: 'line',
        source: casingSrcId,
        layout: { 'line-cap': 'round', 'line-join': 'round' },
        paint: {
          'line-color': '#0a0f14',
          'line-width': isRef ? 7 : 6,
          'line-opacity': 0.72,
        },
      });
      if (isDevSubject) {
        map.addSource(lineSrcId, {
          type: 'geojson',
          data: buildColoredSegmentsGeoJson(
            pts,
            'deviation',
            trk.color,
            validPairs.map(({ dev }) => dev),
            corridorM,
          ),
        });
        map.addLayer({
          id: `track-cmp-line-${safeId}`,
          type: 'line',
          source: lineSrcId,
          layout: { 'line-cap': 'round', 'line-join': 'round' },
          paint: {
            'line-color': ['get', 'color'],
            'line-width': 4,
            'line-opacity': 0.96,
          },
        });
      } else {
        map.addLayer({
          id: `track-cmp-line-${safeId}`,
          type: 'line',
          source: casingSrcId,
          layout: { 'line-cap': 'round', 'line-join': 'round' },
          paint: {
            'line-color': trk.color,
            'line-width': isRef ? 3.8 : 3.5,
            'line-opacity': 0.94,
            ...(isRef ? { 'line-dasharray': [2.5, 1.8] } : {}),
          },
        });
      }
    }

    if (wptFeatures.length > 0) {
      map.addSource('track-wpts-src', {
        type: 'geojson',
        data: { type: 'FeatureCollection', features: wptFeatures },
      });
      map.addLayer({
        id: 'track-wpts-dots',
        type: 'circle',
        source: 'track-wpts-src',
        paint: {
          'circle-color': ['get', 'color'],
          'circle-radius': ['get', 'radius'],
          'circle-stroke-width': 1.5,
          'circle-stroke-color': '#0a0f14',
          'circle-opacity': 0.94,
        },
      });

      // Render compact DOM labels for up to 25 distinct named/dog/start/end points without needing external style glyphs
      const labelFeatures = wptFeatures.filter((f) => f.properties.showLabel).slice(0, 25);
      for (const feat of labelFeatures) {
        const badge = document.createElement('div');
        badge.style.padding = '1px 6px';
        badge.style.borderRadius = '999px';
        badge.style.background = 'rgba(10, 15, 20, 0.86)';
        badge.style.border = `1.5px solid ${feat.properties.color}`;
        badge.style.color = '#f8fafc';
        badge.style.fontSize = '10.5px';
        badge.style.fontWeight = '600';
        badge.style.whiteSpace = 'nowrap';
        badge.style.pointerEvents = 'none';
        badge.textContent = feat.properties.label;
        const m = new maplibregl.Marker({ element: badge, offset: [0, -14], opacityWhenCovered: 0.7 })
          .setLngLat(feat.geometry.coordinates)
          .addTo(map);
        labelMarkersRef.current.push(m);
      }
    }

    const targetBounds = hasCoord ? bounds : hasFallbackCoord ? fallbackBounds : null;
    latestBoundsRef.current = targetBounds;

    if (targetBounds && !targetBounds.isEmpty()) {
      if (lastAuto2DActivityRef.current !== detail.id) {
        lastAuto2DActivityRef.current = detail.id;
        if (!manual3DRef.current && approxBoundsSpanKm(targetBounds) > 25 && is3D) {
          pitchRef.current = 0;
          desiredPitchRef.current = 0;
          setPitch(0);
          setIs3D(false);
          return;
        }
      }
      const hiddenKey = Object.keys(hiddenTracks)
        .filter((k) => hiddenTracks[Number(k)])
        .sort()
        .join(',');
      const cmpKeys = comparableTracks
        .filter((trk) => trk.sourceKind !== 'primary')
        .map((trk) => trk.key)
        .sort()
        .join(',');
      const fitKey = `${detail.id}:${privacyMode ? 1 : 0}:${useSnapped ? 1 : 0}:${hiddenKey}:${cmpKeys}`;
      if (lastFittedKeyRef.current !== fitKey) {
        const immediate = !hasFittedOnceRef.current;
        hasFittedOnceRef.current = true;
        lastFittedKeyRef.current = fitKey;
        fitToBounds(targetBounds, immediate);
      }
    }
  }, [
    detail,
    colorBy,
    useSnapped,
    showRawGhost,
    hiddenTracks,
    hiddenWptCats,
    styleTick,
    privacyMode,
    is3D,
    comparableTracks,
    referenceTrack,
    deviationSummary,
    deviationSubjectTrack,
    corridorM,
  ]);

  // Synchronize live per-track markers (parallel replay + draggable visual offset alignment)
  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;

    const showParallelMarkers = activeTrackStates.length > 1;
    if (!showParallelMarkers) {
      parallelMarkersRef.current.forEach((entry) => entry.marker.remove());
      parallelMarkersRef.current.clear();
      return;
    }

    const activeKeys = new Set(activeTrackStates.map((s) => s.track.key));
    for (const [key, entry] of parallelMarkersRef.current.entries()) {
      if (!activeKeys.has(key)) {
        entry.marker.remove();
        parallelMarkersRef.current.delete(key);
      }
    }

    for (const state of activeTrackStates) {
      const { track, offsetSec, pos } = state;
      const isAnchor = offsetAnchorTrack?.key === track.key;
      const isSelectedForAlign = selectedAlignKey === track.key && !isAnchor;

      let entry = parallelMarkersRef.current.get(track.key);
      if (!entry) {
        const el = document.createElement('div');
        el.style.display = 'flex';
        el.style.flexDirection = 'column';
        el.style.alignItems = 'center';
        el.style.gap = '3px';
        el.style.userSelect = 'none';

        const labelEl = document.createElement('span');
        labelEl.style.padding = '2px 7px';
        labelEl.style.borderRadius = '999px';
        labelEl.style.background = 'rgba(10, 15, 20, 0.9)';
        labelEl.style.color = '#f8fafc';
        labelEl.style.fontSize = '10.5px';
        labelEl.style.fontWeight = '700';
        labelEl.style.whiteSpace = 'nowrap';
        labelEl.style.pointerEvents = 'none';
        labelEl.style.boxShadow = '0 2px 8px rgba(0,0,0,0.45)';

        const dotEl = document.createElement('span');
        dotEl.style.width = '15px';
        dotEl.style.height = '15px';
        dotEl.style.borderRadius = '50%';
        dotEl.style.background = '#ffffff';
        dotEl.style.display = 'inline-block';

        el.appendChild(labelEl);
        el.appendChild(dotEl);

        const marker = new maplibregl.Marker({
          element: el,
          anchor: 'bottom',
          draggable: false,
          opacityWhenCovered: 0.85,
        });

        const handleDragUpdate = () => {
          const curTrack = comparableTracksRef.current.find((c) => c.key === track.key);
          if (!curTrack) return;
          const ll = marker.getLngLat();
          const hit = findNearestPointOnTrack(curTrack, ll.lng, ll.lat);
          if (!hit) return;
          marker.setLngLat([hit.lon, hit.lat]);
          const nextOffset = Math.round(hit.elapsedSec - refTimeSecRef.current);
          const base = hasOwnKey(baseOffsetsRef.current, track.key)
            ? baseOffsetsRef.current[track.key].offsetSec
            : 0;
          const anchorKey = offsetAnchorKeyRef.current;
          setManualShifts((prev) => {
            const anchorShift = anchorKey && hasOwnKey(prev, anchorKey) ? prev[anchorKey] : 0;
            const nextShift = nextOffset - base + anchorShift;
            const curShift = hasOwnKey(prev, track.key) ? prev[track.key] : 0;
            if (curShift === nextShift) return prev;
            if (nextShift === 0) {
              const copy = { ...prev };
              delete copy[track.key];
              return copy;
            }
            return { ...prev, [track.key]: nextShift };
          });
          if (track.key === primaryTrackKeyRef.current) {
            setHoverIdx(hit.idx);
          }
        };

        marker.on('dragstart', () => {
          setPlaying(false);
        });
        marker.on('drag', handleDragUpdate);
        marker.on('dragend', handleDragUpdate);

        el.addEventListener('click', (ev) => {
          if (offsetAnchorKeyRef.current === track.key) return;
          ev.stopPropagation();
          setSelectedAlignKey((cur) => (cur === track.key ? null : track.key));
        });

        entry = { marker, el, dotEl, labelEl };
        parallelMarkersRef.current.set(track.key, entry);
      }

      const shortName = track.label.length > 22 ? `${track.label.slice(0, 21)}…` : track.label;
      const baseInfo = hasOwnKey(baseOffsets, track.key) ? baseOffsets[track.key] : undefined;
      const approxHint = !isAnchor ? getApproxOffsetHint(baseInfo) : null;
      const approxPrefix = approxHint ? '≈' : '';
      const offsetStr = isAnchor
        ? t.route3d.referenceBadge
        : `${approxPrefix}${formatSignedOffset(offsetSec, t.common.minShort, t.common.secShort)}`;
      entry.labelEl.textContent = `${shortName} (${offsetStr})`;
      entry.labelEl.style.border = `1.5px solid ${isSelectedForAlign ? '#facc15' : track.color}`;
      entry.dotEl.style.border = `3px solid ${track.color}`;
      entry.dotEl.style.boxShadow = isSelectedForAlign
        ? `0 0 0 4px rgba(250, 204, 21, 0.45), 0 0 14px ${track.color}`
        : `0 0 10px ${track.color}`;
      entry.el.style.cursor = isSelectedForAlign ? 'grab' : isAnchor ? 'default' : 'pointer';
      const anchorEstHint = isAnchor && track.timeSource === 'estimated' ? t.route3d.estimatedTrackTimeHint : null;
      entry.el.title = isSelectedForAlign
        ? approxHint
          ? `${t.route3d.dragMarkerHint} · ${approxHint}`
          : t.route3d.dragMarkerHint
        : approxHint
          ? `${track.label} — ${approxHint}`
          : anchorEstHint
            ? `${track.label} — ${anchorEstHint}`
            : track.label;
      entry.marker.setDraggable(isSelectedForAlign);
      entry.marker.setLngLat([pos.lon, pos.lat]).addTo(map);
    }
  }, [activeTrackStates, offsetAnchorTrack, selectedAlignKey, baseOffsets, t]);

  useTerrainFollowCamera({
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
  });

  useTrackReplay({
    playing,
    pointCount: primaryPoints.length,
    hoverIdx,
    replaySpeed,
    setHoverIdx,
    setPlaying,
  });

  const handleRunCorrection = async () => {
    if (!detail) return;
    setCorrBusy(true);
    setCorrStatus(null);
    try {
      const res = await api.correctActivity(detail.id, {
        correct_elevation: correctEle,
        position_mode: posMode,
      });
      setCorrStatus(res.messages.map((m) => formatStructuredMessage(m, locale)).join(' · '));
      await loadDetail(detail.id);
    } catch (e) {
      setCorrStatus(fmt(t.common.errorPrefix, { error: (e as Error).message }));
    } finally {
      setCorrBusy(false);
    }
  };

  const handleComputeSegment = async () => {
    if (!detail) return;
    const res = await api.getSegmentStats(detail.id, {
      track_index: primaryTrackIdx,
      start_idx: segStart,
      end_idx: segEnd,
      use_snapped: useSnapped,
      ...(privacyMode !== null ? { apply_privacy: privacyMode } : {}),
    });
    setSegStats(res);
  };

  const chartData = useMemo(() => {
    const maxChartPts = 450;
    const total = primaryPoints.length;
    if (total === 0) return [];
    const devArr =
      deviationSummary && deviationSubjectTrack?.key === primaryTrackKey
        ? deviationSummary.perPointDeviationM
        : null;
    const count = total > maxChartPts ? maxChartPts : total;
    const step = total > maxChartPts ? (total - 1) / (count - 1) : 1;
    const out: {
      idx: number;
      distKm: number;
      eleRaw: number | null;
      eleCorr: number | null;
      speedKmh: number | null;
      hr: number | null;
      deviationM: number | null;
    }[] = [];
    let lastIdx = -1;
    for (let i = 0; i < count; i++) {
      const idx = Math.min(total - 1, Math.round(i * step));
      if (idx === lastIdx) continue;
      lastIdx = idx;
      const p = primaryPoints[idx];
      out.push({
        idx,
        distKm: Number((p.dist_m / 1000).toFixed(2)),
        eleRaw: p.ele_raw,
        eleCorr: p.ele_corrected,
        speedKmh: p.speed_mps != null ? Number((p.speed_mps * 3.6).toFixed(1)) : null,
        hr: p.hr,
        deviationM: devArr && idx < devArr.length ? devArr[idx] : null,
      });
    }
    return out;
  }, [primaryPoints, deviationSummary, deviationSubjectTrack, primaryTrackKey]);

  const activePoint = primaryPoints[hoverIdx];

  const selectedAlignTrack = useMemo(
    () =>
      selectedAlignKey && selectedAlignKey !== offsetAnchorTrack?.key
        ? comparableTracks.find((trk) => trk.key === selectedAlignKey) ?? null
        : null,
    [selectedAlignKey, offsetAnchorTrack, comparableTracks],
  );

  const selectedAlignOffset =
    selectedAlignTrack && hasOwnKey(trackOffsets, selectedAlignTrack.key)
      ? trackOffsets[selectedAlignTrack.key]
      : 0;

  const selectedAlignBaseInfo =
    selectedAlignTrack && hasOwnKey(baseOffsets, selectedAlignTrack.key)
      ? baseOffsets[selectedAlignTrack.key]
      : undefined;
  const selectedAlignApproxHint = getApproxOffsetHint(selectedAlignBaseInfo);

  const updateSelectedOffset = (nextOffsetSec: number) => {
    if (!selectedAlignTrack) return;
    const rounded = Math.round(nextOffsetSec);
    const base = hasOwnKey(baseOffsets, selectedAlignTrack.key) ? baseOffsets[selectedAlignTrack.key].offsetSec : 0;
    const anchorKey = offsetAnchorTrack?.key ?? null;
    setManualShifts((prev) => {
      const anchorShift = anchorKey && hasOwnKey(prev, anchorKey) ? prev[anchorKey] : 0;
      const nextShift = rounded - base + anchorShift;
      if (nextShift === 0) {
        if (!hasOwnKey(prev, selectedAlignTrack.key)) return prev;
        const copy = { ...prev };
        delete copy[selectedAlignTrack.key];
        return copy;
      }
      return { ...prev, [selectedAlignTrack.key]: nextShift };
    });
    if (selectedAlignTrack.key === primaryTrackKey && primaryComparable) {
      const hit = interpolateTrackAtTime(primaryComparable, refTimeSec + rounded);
      if (hit) setHoverIdx(hit.pointIdx);
    }
  };

  const handleSnapSelectedToReferencePos = () => {
    if (!selectedAlignTrack || !offsetAnchorTrack) return;
    const anchorPos = interpolateTrackAtTime(offsetAnchorTrack, refTimeSec);
    if (!anchorPos) return;
    const hit = findNearestPointOnTrack(selectedAlignTrack, anchorPos.lon, anchorPos.lat);
    if (!hit) return;
    const nextOffset = Math.round(hit.elapsedSec - refTimeSec);
    const base = hasOwnKey(baseOffsets, selectedAlignTrack.key) ? baseOffsets[selectedAlignTrack.key].offsetSec : 0;
    const anchorKey = offsetAnchorTrack.key;
    setManualShifts((prev) => {
      const anchorShift = hasOwnKey(prev, anchorKey) ? prev[anchorKey] : 0;
      const nextShift = nextOffset - base + anchorShift;
      if (nextShift === 0) {
        if (!hasOwnKey(prev, selectedAlignTrack.key)) return prev;
        const copy = { ...prev };
        delete copy[selectedAlignTrack.key];
        return copy;
      }
      return { ...prev, [selectedAlignTrack.key]: nextShift };
    });
    if (selectedAlignTrack.key === primaryTrackKey) {
      setHoverIdx(hit.idx);
    }
  };

  const intlLocale = LOCALES[locale].intlLocale;
  const formatLocalizedNumber = (val: number, digits = 0) =>
    val.toLocaleString(intlLocale, { minimumFractionDigits: digits, maximumFractionDigits: digits });

  const legendSummary = useMemo(() => {
    const counts: Record<WaypointCategory, number> = {
      start: 0,
      end: 0,
      named: 0,
      dog: 0,
      point: 0,
    };
    if (detail) {
      detail.tracks.forEach((trk) => {
        if (hiddenTracks[trk.id]) return;
        const pts = useSnapped && trk.snapped_points ? trk.snapped_points : trk.points;
        if (pts.length >= 2) {
          counts.start += 1;
          counts.end += 1;
        }
        trk.waypoints.forEach((wpt) => {
          counts[classifyWaypoint(wpt)] += 1;
        });
      });
    }

    let scaleLabel: string | null = null;
    if (colorBy === 'deviation' && deviationSummary) {
      scaleLabel = `≤ ${formatLocalizedNumber(corridorM, 0)} ${t.common.meterUnit} / ${formatLocalizedNumber(corridorM * 2, 0)}+ ${t.common.meterUnit}`;
    } else if (primaryPoints.length >= 2 && colorBy !== 'track') {
      const vals = primaryPoints
        .map((p) => metricForColorBy(p, colorBy))
        .filter((v): v is number => v !== null && Number.isFinite(v));
      if (vals.length) {
        const { min: minV, max: maxV } = computeMinMax(vals);
        if (maxV - minV > 0.001) {
          if (colorBy === 'speed')
            scaleLabel = `${formatLocalizedNumber(minV, 1)} – ${formatLocalizedNumber(maxV, 1)} ${t.common.speedUnit}`;
          else if (colorBy === 'elevation')
            scaleLabel = `${formatLocalizedNumber(Math.round(minV), 0)} – ${formatLocalizedNumber(Math.round(maxV), 0)} ${t.common.meterUnit}`;
          else if (colorBy === 'hr')
            scaleLabel = `${formatLocalizedNumber(Math.round(minV), 0)} – ${formatLocalizedNumber(Math.round(maxV), 0)} ${t.common.bpmUnit}`;
          else if (colorBy === 'grade')
            scaleLabel = `${formatLocalizedNumber(minV, 1)}% – ${formatLocalizedNumber(maxV, 1)}%`;
        }
      }
    }

    return { counts, scaleLabel };
  }, [detail, hiddenTracks, useSnapped, primaryPoints, colorBy, deviationSummary, corridorM, intlLocale, t]);

  return (
    <>
      <div className="page-header">
        <div>
          <h2 className="page-title">{t.route3d.title}</h2>
          <p className="page-subtitle">{t.route3d.subtitle}</p>
        </div>

        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
          <select
            className="select"
            value={activeId ?? ''}
            onChange={(e) => onSelectActivityId(Number(e.target.value))}
          >
            {gpsActivities.map((a) => (
              <option key={a.id} value={a.id}>
                [{a.device_type === 'alpha' ? t.route3d.alphaTag : t.route3d.watchTag}] {a.name} (
                {formatDistance(a.distance_m, locale)})
              </option>
            ))}
          </select>

          <select
            className="select"
            value={layerKey}
            onChange={(e) => setLayerKey(e.target.value as MapLayerKey)}
          >
            {Object.keys(MAP_LAYERS).map((k) => (
              <option key={k} value={k}>
                {(t.mapLayers as Record<string, string>)[k] || k}
              </option>
            ))}
          </select>

          <button
            className={`btn ${is3D ? 'btn-active' : ''}`}
            title={!is3D && !manual3DRef.current ? t.route3d.auto2DHint : undefined}
            onClick={() => {
              manual3DRef.current = true;
              const next3D = !is3D;
              const nextPitch = next3D ? Math.max(pitchRef.current, 58) : 0;
              pitchRef.current = nextPitch;
              desiredPitchRef.current = nextPitch;
              setPitch(nextPitch);
              setIs3D(next3D);
            }}
          >
            <Mountain size={15} /> {is3D ? t.route3d.terrainOn : t.route3d.map2D}
          </button>
        </div>
      </div>

      {detailError && (
        <div className="alert alert-error" role="alert">
          {fmt(t.common.errorPrefix, { error: detailError })}
        </div>
      )}

      {/* Correction & Snapping Panel */}
      <div className="card" style={{ display: 'flex', flexWrap: 'wrap', gap: 12, alignItems: 'center' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontWeight: 600, fontSize: 13 }}>
          <SlidersHorizontal size={15} color="#38bdf8" />
          <span>{t.route3d.correctionLabel}</span>
        </div>

        <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 13 }}>
          <input
            type="checkbox"
            checked={correctEle}
            onChange={(e) => setCorrectEle(e.target.checked)}
          />
          {t.route3d.correctElevation}
        </label>

        <select
          className="select"
          value={posMode}
          onChange={(e) => setPosMode(e.target.value as PositionMode)}
        >
          <option value="filter">{t.route3d.posFilter}</option>
          <option value="snap_trail">{t.route3d.posSnapTrail}</option>
          <option value="snap_bicycle">{t.route3d.posSnapBike}</option>
          <option value="snap_road">{t.route3d.posSnapRoad}</option>
          <option value="none">{t.route3d.posNone}</option>
        </select>

        <button className="btn btn-primary btn-sm" disabled={corrBusy || !detail} onClick={handleRunCorrection}>
          <Sparkles size={14} /> {corrBusy ? t.route3d.correcting : t.route3d.runCorrection}
        </button>

        {detail && (
          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' }}>
            <span className={`badge ${detail.is_elevation_corrected ? 'badge-green' : 'badge-amber'}`}>
              {detail.is_elevation_corrected
                ? fmt(t.route3d.statusDemCorrected, { provider: detail.elevation_provider || 'DEM' })
                : t.route3d.statusRawEle}
            </span>
            <span className={`badge ${detail.is_snapped ? 'badge-blue' : ''}`}>
              {detail.is_snapped ? t.route3d.statusSnapped : t.route3d.statusNotSnapped}
            </span>
          </div>
        )}

        <div style={{ marginLeft: 'auto', display: 'flex', gap: 8, alignItems: 'center' }}>
          <select
            className="select"
            value={colorBy}
            onChange={(e) => setColorBy(e.target.value as ColorBy)}
          >
            <option value="speed">{t.route3d.colorSpeed}</option>
            <option value="elevation">{t.route3d.colorEle}</option>
            <option value="hr">{t.route3d.colorHr}</option>
            <option value="grade">{t.route3d.colorGrade}</option>
            <option value="track">{t.route3d.colorTrack}</option>
            {(deviationSummary || isReferenceLoading) && <option value="deviation">{t.route3d.colorDeviation}</option>}
          </select>

          {primaryTrack?.snapped_points && (
            <label style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 12.5 }}>
              <input
                type="checkbox"
                checked={useSnapped}
                onChange={(e) => setUseSnapped(e.target.checked)}
              />
              {t.route3d.showCorrected}
            </label>
          )}
        </div>
      </div>

      {corrStatus && <div className="alert alert-info">{corrStatus}</div>}

      {/* Track Comparison, Reference Overlay, Deviation & Time Offsets */}
      {detail && (
        <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center' }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontWeight: 600, fontSize: 13 }}>
              <GitCompare size={15} color="#facc15" />
              <span>{t.route3d.compareTitle}</span>
            </div>

            <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12.5 }}>
              <span style={{ color: 'var(--muted)' }}>{t.route3d.referenceTrackLabel}</span>
              <select
                className="select"
                style={{ fontSize: 12, padding: '5px 8px' }}
                value={referenceSpec}
                onChange={(e) => {
                  const val = e.target.value;
                  if (val.startsWith('act:')) {
                    const failKey = `${privacyCacheKey}:${Number(val.slice(4))}`;
                    if (hasOwnKey(failedExternalLoadsRef.current, failKey)) {
                      const copy = { ...failedExternalLoadsRef.current };
                      delete copy[failKey];
                      failedExternalLoadsRef.current = copy;
                      setFailedExternalLoads(copy);
                      setCompareRetryTick((n) => n + 1);
                    }
                  } else if (val.startsWith('plan:')) {
                    const failKey = `${privacyCacheKey}:plan:${Number(val.slice(5))}`;
                    if (hasOwnKey(failedExternalLoadsRef.current, failKey)) {
                      const copy = { ...failedExternalLoadsRef.current };
                      delete copy[failKey];
                      failedExternalLoadsRef.current = copy;
                      setFailedExternalLoads(copy);
                      setCompareRetryTick((n) => n + 1);
                    }
                  }
                  setReferenceSpec(val);
                  if (val && colorBy !== 'deviation') {
                    setColorBy('deviation');
                  }
                }}
              >
                <option value="">{t.route3d.referenceNone}</option>
                {detail.tracks.length > 1 && (
                  <optgroup label={t.route3d.referenceGroupCurrent}>
                    {detail.tracks.map((trk) => (
                      <option key={`track:${trk.id}`} value={`track:${trk.id}`}>
                        {trk.track_name}
                      </option>
                    ))}
                  </optgroup>
                )}
                {gpsActivities.filter((a) => a.id !== detail.id).length > 0 && (
                  <optgroup label={t.route3d.referenceGroupActivities}>
                    {gpsActivities
                      .filter((a) => a.id !== detail.id)
                      .map((a) => (
                        <option key={`act:${a.id}`} value={`act:${a.id}`}>
                          {a.name} ({formatDistance(a.distance_m, locale)})
                        </option>
                      ))}
                  </optgroup>
                )}
                {plannedRoutes.filter((r) => r.id != null).length > 0 && (
                  <optgroup label={t.route3d.referenceGroupPlanned}>
                    {plannedRoutes
                      .filter((r) => r.id != null)
                      .map((r) => (
                        <option key={`plan:${r.id}`} value={`plan:${r.id}`}>
                          {r.name} ({formatDistance(r.distance_m, locale)})
                        </option>
                      ))}
                  </optgroup>
                )}
              </select>
            </label>

            {gpsActivities.filter(
              (a) =>
                a.id !== detail.id &&
                (!overlayActivityIds.includes(a.id) ||
                  hasOwnKey(failedExternalLoads, `${privacyCacheKey}:${a.id}`)),
            ).length > 0 && (
              <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12.5 }}>
                <span style={{ color: 'var(--muted)' }}>{t.route3d.addOverlayLabel}</span>
                <select
                  className="select"
                  style={{ fontSize: 12, padding: '5px 8px' }}
                  value=""
                  onChange={(e) => {
                    const id = Number(e.target.value);
                    if (Number.isFinite(id) && id > 0) {
                      const failKey = `${privacyCacheKey}:${id}`;
                      if (hasOwnKey(failedExternalLoadsRef.current, failKey)) {
                        const copy = { ...failedExternalLoadsRef.current };
                        delete copy[failKey];
                        failedExternalLoadsRef.current = copy;
                        setFailedExternalLoads(copy);
                        setCompareRetryTick((n) => n + 1);
                      }
                      setOverlayActivityIds((prev) => (prev.includes(id) ? prev : [...prev, id]));
                    }
                  }}
                >
                  <option value="">{t.route3d.addOverlayPlaceholder}</option>
                  {gpsActivities
                    .filter(
                      (a) =>
                        a.id !== detail.id &&
                        (!overlayActivityIds.includes(a.id) ||
                          hasOwnKey(failedExternalLoads, `${privacyCacheKey}:${a.id}`)),
                    )
                    .map((a) => (
                      <option key={a.id} value={a.id}>
                        {a.name} ({formatDistance(a.distance_m, locale)})
                      </option>
                    ))}
                </select>
              </label>
            )}

            {referenceTrack && (
              <label style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 12.5 }}>
                <span style={{ color: 'var(--muted)' }}>{t.route3d.corridorTolerance}</span>
                <select
                  className="select"
                  style={{ fontSize: 12, padding: '4px 8px' }}
                  value={corridorM}
                  onChange={(e) => setCorridorM(Number(e.target.value))}
                >
                  {[5, 10, 15, 25, 50].map((m) => (
                    <option key={m} value={m}>
                      {formatLocalizedNumber(m, 0)} {t.common.meterUnit}
                    </option>
                  ))}
                </select>
              </label>
            )}
          </div>

          {compareErrorText && (
            <div className="alert alert-error" role="alert" style={{ fontSize: 12.5 }}>
              {compareErrorText}
            </div>
          )}

          {/* Deviation summary KPIs when a reference track is active */}
          {deviationSummary && deviationSubjectTrack && (
            <div
              style={{
                display: 'flex',
                flexDirection: 'column',
                gap: 6,
                padding: '8px 12px',
                borderRadius: 10,
                background: 'var(--surface-2)',
                border: '1px solid var(--border)',
                fontSize: 12.5,
              }}
            >
              <div style={{ fontSize: 11.5, fontWeight: 600, color: 'var(--muted)' }}>
                {fmt(t.route3d.deviationForTrack, { track: deviationSubjectTrack.label })}
              </div>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 16, alignItems: 'center' }}>
                <div>
                  <span style={{ color: 'var(--muted)', fontSize: 11.5 }}>
                    {fmt(t.route3d.withinCorridor, { tol: formatLocalizedNumber(corridorM, 0) })}
                  </span>
                  <div
                    className="mono"
                    style={{
                      fontWeight: 700,
                      color:
                        deviationSummary.withinCorridorPct >= 80
                          ? '#86efac'
                          : deviationSummary.withinCorridorPct >= 55
                            ? '#fde047'
                            : '#fca5a5',
                    }}
                  >
                    {fmt(t.common.percentValue, {
                      val: formatLocalizedNumber(deviationSummary.withinCorridorPct, 0),
                    })}
                  </div>
                </div>
                <div>
                  <span style={{ color: 'var(--muted)', fontSize: 11.5 }}>{t.route3d.avgMaxDeviation}</span>
                  <div className="mono" style={{ fontWeight: 700 }}>
                    {formatLocalizedNumber(deviationSummary.avgDeviationM, 1)} {t.common.meterUnit} /{' '}
                    {formatLocalizedNumber(deviationSummary.maxDeviationM, 1)} {t.common.meterUnit}
                  </div>
                </div>
                <div>
                  <span style={{ color: 'var(--muted)', fontSize: 11.5 }}>{t.route3d.distVsRef}</span>
                  <div className="mono" style={{ fontWeight: 700 }}>
                    {formatDistance(deviationSummary.primaryDistM, locale)} /{' '}
                    {formatDistance(deviationSummary.referenceDistM, locale)}
                  </div>
                </div>
                <button
                  type="button"
                  className="btn btn-sm"
                  style={{ marginLeft: 'auto' }}
                  onClick={() => {
                    scrubFollowRef.current = true;
                    setPlaying(false);
                    if (deviationSubjectTrack.key === primaryTrackKey) {
                      setHoverIdx(deviationSummary.maxDeviationIdx);
                    } else if (primaryComparable && primaryComparable.elapsedSec.length > 0) {
                      const subjT = deviationSubjectTrack.elapsedSec[deviationSummary.maxDeviationIdx] ?? 0;
                      const subjOff = hasOwnKey(trackOffsets, deviationSubjectTrack.key)
                        ? trackOffsets[deviationSubjectTrack.key]
                        : 0;
                      const primOff = hasOwnKey(trackOffsets, primaryComparable.key)
                        ? trackOffsets[primaryComparable.key]
                        : 0;
                      const hit = interpolateTrackAtTime(primaryComparable, subjT - subjOff + primOff);
                      if (hit) setHoverIdx(hit.pointIdx);
                    }
                  }}
                >
                  <Crosshair size={13} /> {t.route3d.jumpToMaxDev}
                </button>
              </div>
            </div>
          )}

          {/* Parallel tracks & interactive time-offset alignment */}
          {comparisonChipTracks.length >= 2 && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }}>
                {comparisonChipTracks.map(({ track: trk, isHidden }) => {
                  const isAnchor = !isHidden && offsetAnchorTrack?.key === trk.key;
                  const isOverlayItem =
                    trk.sourceKind === 'overlay_activity' &&
                    trk.activityId != null &&
                    trk.key !== referenceTrack?.key;
                  const offsetVal = hasOwnKey(trackOffsets, trk.key) ? trackOffsets[trk.key] : 0;
                  const baseInfo = !isHidden && hasOwnKey(baseOffsets, trk.key) ? baseOffsets[trk.key] : undefined;
                  const approxHint = !isAnchor && !isHidden ? getApproxOffsetHint(baseInfo) : null;
                  const approxPrefix = approxHint ? '≈' : '';
                  const isSel = !isHidden && selectedAlignKey === trk.key && !isAnchor;
                  const offsetLabel = isAnchor
                    ? t.route3d.referenceBadge
                    : `${approxPrefix}${formatSignedOffset(offsetVal, t.common.minShort, t.common.secShort)}`;
                  const anchorEstHint =
                    isAnchor && trk.timeSource === 'estimated' ? t.route3d.estimatedTrackTimeHint : null;
                  const chipContent = (
                    <>
                      <span
                        style={{
                          width: 9,
                          height: 9,
                          borderRadius: '50%',
                          background: trk.color,
                          display: 'inline-block',
                        }}
                      />
                      <span style={{ fontWeight: isSel || isAnchor ? 600 : 400 }}>{trk.label}</span>
                      {!isHidden && (
                        <span
                          className="mono"
                          title={approxHint ?? anchorEstHint ?? undefined}
                          style={{
                            fontSize: 11,
                            padding: '1px 5px',
                            borderRadius: 6,
                            background: isAnchor ? 'rgba(250,204,21,0.18)' : 'rgba(56,189,248,0.14)',
                            color: isAnchor ? '#fde047' : '#bae6fd',
                          }}
                        >
                          {offsetLabel}
                        </span>
                      )}
                    </>
                  );
                  return (
                    <div
                      key={trk.key}
                      title={approxHint ?? anchorEstHint ?? undefined}
                      style={{
                        display: 'inline-flex',
                        alignItems: 'center',
                        gap: 6,
                        padding: '4px 9px',
                        borderRadius: 999,
                        fontSize: 12,
                        opacity: isHidden ? 0.5 : 1,
                        background: isSel ? 'rgba(250, 204, 21, 0.16)' : 'var(--surface-2)',
                        border: `1.5px solid ${isSel ? '#facc15' : isAnchor ? trk.color : 'var(--border)'}`,
                      }}
                    >
                      {isOverlayItem && (
                        <input
                          type="checkbox"
                          checked={!isHidden}
                          aria-label={fmt(t.route3d.toggleOverlayTrack, { track: trk.label })}
                          onChange={() => {
                            if (!isHidden && selectedAlignKey === trk.key) {
                              setSelectedAlignKey(null);
                            }
                            setHiddenOverlayKeys((prev) => ({ ...prev, [trk.key]: !prev[trk.key] }));
                          }}
                          style={{ margin: 0, cursor: 'pointer' }}
                        />
                      )}
                      {!isAnchor && !isHidden ? (
                        <button
                          type="button"
                          aria-pressed={isSel}
                          onClick={() => setSelectedAlignKey((cur) => (cur === trk.key ? null : trk.key))}
                          style={{
                            display: 'inline-flex',
                            alignItems: 'center',
                            gap: 6,
                            padding: 0,
                            border: 'none',
                            background: 'transparent',
                            color: 'inherit',
                            font: 'inherit',
                            cursor: 'pointer',
                          }}
                        >
                          {chipContent}
                        </button>
                      ) : (
                        <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>{chipContent}</span>
                      )}
                      {isOverlayItem && (
                        <button
                          type="button"
                          className="btn btn-sm"
                          style={{ padding: '1px 3px', border: 'none', background: 'transparent' }}
                          title={t.route3d.removeOverlay}
                          onClick={(ev) => {
                            ev.stopPropagation();
                            const rmId = trk.activityId!;
                            const rmPrefix = `act-${rmId}-trk-`;
                            setOverlayActivityIds((prev) => prev.filter((x) => x !== rmId));
                            setHiddenOverlayKeys((prev) => {
                              const next: Record<string, boolean> = {};
                              for (const k of Object.keys(prev)) {
                                if (!k.startsWith(rmPrefix)) next[k] = prev[k];
                              }
                              return next;
                            });
                            if (selectedAlignKey?.startsWith(rmPrefix)) setSelectedAlignKey(null);
                          }}
                        >
                          <X size={12} />
                        </button>
                      )}
                    </div>
                  );
                })}
              </div>

              <div style={{ fontSize: 11.5, color: 'var(--muted)', display: 'flex', flexWrap: 'wrap', gap: 12 }}>
                <span>{t.route3d.offsetControlHint}</span>
                {followCamera && activeUnits.length >= 2 && (
                  <span style={{ color: '#86efac' }}>
                    {fmt(t.route3d.parallelAutoZoomHint, { count: formatLocalizedNumber(activeUnits.length, 0) })}
                  </span>
                )}
              </div>

              {selectedAlignTrack && (
                <div
                  style={{
                    display: 'flex',
                    flexWrap: 'wrap',
                    gap: 8,
                    alignItems: 'center',
                    padding: '8px 12px',
                    borderRadius: 10,
                    background: 'rgba(250, 204, 21, 0.08)',
                    border: '1px solid rgba(250, 204, 21, 0.35)',
                    fontSize: 12,
                  }}
                >
                  <strong style={{ color: '#fde047' }} title={selectedAlignApproxHint ?? undefined}>
                    {fmt(t.route3d.selectedForAlign, {
                      track: selectedAlignTrack.label,
                      offset: `${selectedAlignApproxHint ? '≈' : ''}${formatSignedOffset(selectedAlignOffset, t.common.minShort, t.common.secShort)}`,
                    })}
                  </strong>

                  <label style={{ display: 'flex', alignItems: 'center', gap: 6, flex: '1 1 200px', minWidth: 160 }}>
                    <span style={{ color: 'var(--muted)' }}>{t.route3d.offsetLabel}</span>
                    <input
                      type="range"
                      min={Math.min(-300, selectedAlignOffset - 120)}
                      max={Math.max(300, selectedAlignOffset + 120)}
                      step={1}
                      value={selectedAlignOffset}
                      onChange={(e) => updateSelectedOffset(Number(e.target.value))}
                      style={{ flex: 1 }}
                    />
                  </label>

                  {[-10, -1, 1, 10].map((delta) => (
                    <button
                      key={delta}
                      type="button"
                      className="btn btn-sm"
                      style={{ padding: '3px 7px', fontSize: 11.5 }}
                      onClick={() => updateSelectedOffset(selectedAlignOffset + delta)}
                    >
                      {delta > 0 ? `+${delta}${t.common.secShort}` : `${delta}${t.common.secShort}`}
                    </button>
                  ))}

                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={() => updateSelectedOffset(0)}
                  >
                    {t.route3d.autoAlignStart}
                  </button>

                  {offsetAnchorTrack && (
                    <button
                      type="button"
                      className="btn btn-sm btn-primary"
                      onClick={handleSnapSelectedToReferencePos}
                    >
                      <Crosshair size={12} /> {t.route3d.snapToRefPos}
                    </button>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {/* 3D Map */}
      <div className="map-container">
        <div ref={mapContainerRef} style={{ width: '100%', height: '100%' }} />

        <div className="map-overlay-top">
          <div className="map-overlay-panel">
            <button
              className="btn btn-sm btn-primary"
              onClick={() => {
                if (hoverIdx >= primaryPoints.length - 1) setHoverIdx(0);
                setPlaying((p) => !p);
              }}
            >
              {playing ? <Pause size={13} /> : <Play size={13} />}
              <span>{playing ? t.route3d.pause : t.route3d.play}</span>
            </button>

            <label style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 12 }}>
              <input
                type="checkbox"
                checked={followCamera}
                onChange={(e) => setFollowCamera(e.target.checked)}
              />
              {t.route3d.followCamera}
            </label>

            <button
              className="btn btn-sm"
              onClick={() => fitToBounds(latestBoundsRef.current, false)}
              disabled={!latestBoundsRef.current}
              title={t.route3d.fitTrack}
            >
              <LocateFixed size={13} />
              <span>{t.route3d.fitTrack}</span>
            </button>

            <div
              style={{
                display: 'flex',
                flexWrap: 'wrap',
                alignItems: 'center',
                gap: 8,
                borderLeft: '1px solid var(--border)',
                paddingLeft: 8,
              }}
            >
              <label style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 12 }}>
                <span className="tabular" style={{ minWidth: 58 }}>
                  {t.route3d.tiltLabel} {pitch}°
                </span>
                <input
                  type="range"
                  min={0}
                  max={80}
                  step={1}
                  value={pitch}
                  onChange={(e) => {
                    const nextPitch = Number(e.target.value);
                    pitchRef.current = nextPitch;
                    desiredPitchRef.current = nextPitch;
                    smoothPitchRef.current = nextPitch;
                    setPitch(nextPitch);
                    if (nextPitch > 0 && !is3D) {
                      manual3DRef.current = true;
                      setIs3D(true);
                    } else {
                      mapRef.current?.setPitch(nextPitch);
                    }
                  }}
                  style={{ width: 68 }}
                />
              </label>

              <label style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 12 }}>
                <span className="tabular" style={{ minWidth: 74 }}>
                  {t.route3d.rotateLabel} {bearing}°
                </span>
                <input
                  type="range"
                  min={-180}
                  max={180}
                  step={1}
                  value={bearing}
                  onChange={(e) => {
                    const nextBearing = Number(e.target.value);
                    bearingRef.current = nextBearing;
                    setBearing(nextBearing);
                    mapRef.current?.setBearing(nextBearing);
                  }}
                  style={{ width: 76 }}
                />
              </label>

              <button
                type="button"
                className="btn btn-sm"
                onClick={() => {
                  const nextPitch = 72;
                  pitchRef.current = nextPitch;
                  desiredPitchRef.current = nextPitch;
                  smoothPitchRef.current = nextPitch;
                  setPitch(nextPitch);
                  if (!is3D) {
                    manual3DRef.current = true;
                    setIs3D(true);
                  } else {
                    mapRef.current?.easeTo({ pitch: nextPitch, duration: 350, freezeElevation: true });
                  }
                }}
                title={t.route3d.sideView}
              >
                <Eye size={13} />
                <span>{t.route3d.sideView}</span>
              </button>

              <button
                type="button"
                className="btn btn-sm"
                onClick={() => {
                  bearingRef.current = 0;
                  setBearing(0);
                  mapRef.current?.easeTo({ bearing: 0, duration: 300, freezeElevation: true });
                }}
                title={t.route3d.northUp}
              >
                <RotateCcw size={13} />
              </button>

              <label
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 6,
                  fontSize: 12,
                  opacity: is3D ? 1 : 0.4,
                }}
              >
                <span className="tabular" style={{ minWidth: 68 }}>
                  {t.route3d.terrainExag} {exaggeration.toFixed(1)}x
                </span>
                <input
                  type="range"
                  min={1}
                  max={2.5}
                  step={0.1}
                  value={exaggeration}
                  disabled={!is3D}
                  onChange={(e) => setExaggeration(Number(e.target.value))}
                  style={{ width: 68 }}
                />
              </label>
            </div>

            {primaryTrack?.snapped_points && (
              <label style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 12 }}>
                <input
                  type="checkbox"
                  checked={showRawGhost}
                  onChange={(e) => setShowRawGhost(e.target.checked)}
                />
                {t.route3d.rawGhost}
              </label>
            )}
          </div>

          {detail && detail.tracks.length > 1 && (
            <div className="map-overlay-panel">
              {detail.tracks.map((trk) => (
                <label
                  key={trk.id}
                  style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 12, cursor: 'pointer' }}
                >
                  <input
                    type="checkbox"
                    checked={!hiddenTracks[trk.id]}
                    onChange={() =>
                      setHiddenTracks((prev) => ({ ...prev, [trk.id]: !prev[trk.id] }))
                    }
                  />
                  <span
                    style={{
                      width: 10,
                      height: 10,
                      borderRadius: '50%',
                      background: trk.color,
                      display: 'inline-block',
                    }}
                  />
                  <span>{trk.track_name}</span>
                </label>
              ))}
            </div>
          )}
        </div>

        {detail && (
          <div className="map-overlay-bottom-left">
            <div className="map-overlay-panel" style={{ flexDirection: 'column', alignItems: 'flex-start', gap: 6 }}>
              <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 10, fontSize: 11.5 }}>
                <span style={{ fontWeight: 700, color: 'var(--muted)', textTransform: 'uppercase', letterSpacing: '0.04em' }}>
                  {t.route3d.legendTitle}
                </span>
                {legendSummary.scaleLabel && (
                  <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                    <span
                      style={{
                        width: 68,
                        height: 8,
                        borderRadius: 999,
                        background:
                          colorBy === 'deviation'
                            ? 'linear-gradient(90deg, #22c55e 0%, #facc15 50%, #ef4444 100%)'
                            : 'linear-gradient(90deg, #38bdf8 0%, #22c55e 33%, #facc15 66%, #ef4444 100%)',
                        display: 'inline-block',
                      }}
                    />
                    <span className="mono" style={{ fontSize: 11 }}>{legendSummary.scaleLabel}</span>
                  </span>
                )}
              </div>

              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, fontSize: 11.5 }}>
                {(
                  [
                    ['start', t.route3d.wptStart],
                    ['end', t.route3d.wptEnd],
                    ['named', t.route3d.wptNamed],
                    ['dog', t.route3d.wptDog],
                    ['point', t.route3d.wptPoint],
                  ] as [WaypointCategory, string][]
                )
                  .filter(([cat]) => legendSummary.counts[cat] > 0)
                  .map(([cat, label]) => (
                    <label
                      key={cat}
                      style={{
                        display: 'inline-flex',
                        alignItems: 'center',
                        gap: 5,
                        cursor: 'pointer',
                        opacity: hiddenWptCats[cat] ? 0.45 : 1,
                      }}
                    >
                      <input
                        type="checkbox"
                        checked={!hiddenWptCats[cat]}
                        onChange={() =>
                          setHiddenWptCats((prev) => ({ ...prev, [cat]: !prev[cat] }))
                        }
                      />
                      <span
                        style={{
                          width: cat === 'point' ? 8 : 10,
                          height: cat === 'point' ? 8 : 10,
                          borderRadius: '50%',
                          background: WPT_STYLES[cat].color,
                          border: '1.5px solid #0a0f14',
                          display: 'inline-block',
                        }}
                      />
                      <span>
                        {label} ({legendSummary.counts[cat]})
                      </span>
                    </label>
                  ))}
              </div>
            </div>
          </div>
        )}
      </div>

      {/* Timeline scrub & playback speed bar */}
      {primaryPoints.length >= 2 && (
        <div
          className="card"
          style={{ display: 'flex', flexWrap: 'wrap', gap: 12, alignItems: 'center', padding: '12px 16px' }}
        >
          <button
            type="button"
            className="btn btn-sm btn-primary"
            onClick={() => {
              if (hoverIdx >= primaryPoints.length - 1) setHoverIdx(0);
              setPlaying((p) => !p);
            }}
          >
            {playing ? <Pause size={13} /> : <Play size={13} />}
            <span>{playing ? t.route3d.pause : t.route3d.play}</span>
          </button>

          <span style={{ fontSize: 12, color: 'var(--muted)', fontWeight: 600 }}>
            {t.route3d.timelineLabel}
          </span>

          <input
            type="range"
            min={0}
            max={primaryPoints.length - 1}
            step={1}
            value={Math.min(hoverIdx, primaryPoints.length - 1)}
            onChange={(e) => {
              scrubFollowRef.current = true;
              setHoverIdx(Number(e.target.value));
            }}
            style={{ flex: '1 1 240px', minWidth: 160 }}
          />

          <div className="mono" style={{ fontSize: 12, whiteSpace: 'nowrap' }}>
            {(() => {
              const t0 = primaryPoints[0]?.time ? Date.parse(primaryPoints[0].time) : NaN;
              const tCur = activePoint?.time ? Date.parse(activePoint.time) : NaN;
              if (Number.isFinite(t0) && Number.isFinite(tCur) && tCur >= t0) {
                return `${formatDuration((tCur - t0) / 1000, locale)} · ${formatDateTime(activePoint.time, locale)}`;
              }
              return `${hoverIdx + 1} / ${primaryPoints.length}`;
            })()}
          </div>

          <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12 }}>
            <span style={{ color: 'var(--muted)' }}>{t.route3d.replaySpeedLabel}</span>
            <select
              className="select"
              style={{ padding: '4px 8px', fontSize: 12 }}
              value={replaySpeed}
              onChange={(e) => setReplaySpeed(Number(e.target.value))}
            >
              <option value={0.5}>0.5x</option>
              <option value={1}>1x</option>
              <option value={2}>2x</option>
              <option value={4}>4x</option>
              <option value={8}>8x</option>
            </select>
          </label>
        </div>
      )}

      {/* Live cursor metrics + interactive profile */}
      {activePoint && (
        <div className="card" style={{ display: 'flex', flexWrap: 'wrap', gap: 18, alignItems: 'center' }}>
          <div>
            <span style={{ color: 'var(--muted)', fontSize: 12 }}>{t.overview.cols.distance}</span>
            <div className="mono" style={{ fontWeight: 700 }}>{formatDistance(activePoint.dist_m, locale)}</div>
          </div>
          <div>
            <span style={{ color: 'var(--muted)', fontSize: 12 }}>{t.training.paceSpeed}</span>
            <div className="mono" style={{ fontWeight: 700 }}>
              {formatSpeedKmh(activePoint.speed_mps, locale)} ({formatPace(activePoint.speed_mps, locale)})
            </div>
          </div>
          <div>
            <span style={{ color: 'var(--muted)', fontSize: 12 }}>{t.route3d.elevationGainLoss}</span>
            <div className="mono" style={{ fontWeight: 700 }}>
              {activePoint.ele_corrected ?? activePoint.ele_raw ?? '–'} {t.common.meterUnit}{' '}
              <span style={{ color: 'var(--muted)', fontWeight: 400 }}>
                {activePoint.ele_corrected != null
                  ? `(${t.route3d.rawPrefix}: ${activePoint.ele_raw ?? '–'} ${t.common.meterUnit})`
                  : `(${t.route3d.rawPrefix})`}
              </span>
            </div>
          </div>
          <div>
            <span style={{ color: 'var(--muted)', fontSize: 12 }}>{t.route3d.gradeHr}</span>
            <div className="mono" style={{ fontWeight: 700 }}>
              {activePoint.grade_pct != null ? `${activePoint.grade_pct}%` : '–'} ·{' '}
              {activePoint.hr != null ? `${activePoint.hr} ${t.common.bpmUnit}` : '–'}
            </div>
          </div>
        </div>
      )}

      <div className="card">
        <div className="card-title">
          <span>{t.route3d.profileTitle}</span>
          <span className="mono" style={{ fontSize: 12 }}>
            {t.route3d.pointCounter} {hoverIdx + 1} / {primaryPoints.length}
          </span>
        </div>
        <div style={{ width: '100%', height: 240 }}>
          <ResponsiveContainer>
            <ComposedChart
              data={chartData}
              onMouseMove={(state) => {
                if (state?.activeTooltipIndex !== undefined) {
                  const pt = chartData[state.activeTooltipIndex];
                  setHoverIdx(pt ? pt.idx : state.activeTooltipIndex);
                }
              }}
            >
              <CartesianGrid stroke="#233140" strokeDasharray="3 3" />
              <XAxis dataKey="distKm" stroke="#8b9bb0" fontSize={11} unit={` ${t.common.kmUnit}`} />
              <YAxis yAxisId="ele" stroke="#8b9bb0" fontSize={11} unit={` ${t.common.meterUnit}`} domain={['auto', 'auto']} />
              <YAxis yAxisId="spd" orientation="right" stroke="#38bdf8" fontSize={11} unit={` ${t.common.speedUnit}`} />
              {deviationSummary && deviationSubjectTrack?.key === primaryTrackKey && (
                <YAxis
                  yAxisId="dev"
                  orientation="right"
                  stroke="#f97316"
                  fontSize={11}
                  unit={` ${t.common.meterUnit}`}
                  tickFormatter={(v: number) => formatLocalizedNumber(v, 0)}
                />
              )}
              <Tooltip
                contentStyle={{ background: '#111921', border: '1px solid #233140', borderRadius: 10 }}
                labelFormatter={(label) =>
                  typeof label === 'number' ? `${formatLocalizedNumber(label, 2)} ${t.common.kmUnit}` : String(label)
                }
                formatter={(value, name, item) => {
                  if (typeof value === 'number' && Number.isFinite(value)) {
                    const key = item?.dataKey;
                    if (key === 'deviationM') {
                      return [`${formatLocalizedNumber(value, 1)} ${t.common.meterUnit}`, name];
                    }
                    if (key === 'speedKmh') {
                      return [`${formatLocalizedNumber(value, 1)} ${t.common.speedUnit}`, name];
                    }
                    if (key === 'eleCorr' || key === 'eleRaw') {
                      return [`${formatLocalizedNumber(value, 1)} ${t.common.meterUnit}`, name];
                    }
                    return [formatLocalizedNumber(value, 1), name];
                  }
                  return [value, name];
                }}
              />
              {segEnd > segStart && primaryPoints[segStart] && primaryPoints[segEnd] && (
                <ReferenceArea
                  yAxisId="ele"
                  x1={Number((primaryPoints[segStart].dist_m / 1000).toFixed(2))}
                  x2={Number((primaryPoints[segEnd].dist_m / 1000).toFixed(2))}
                  fill="rgba(34, 197, 94, 0.14)"
                />
              )}
              <Area
                yAxisId="ele"
                type="monotone"
                dataKey="eleCorr"
                name={t.route3d.terrainEle}
                stroke="#22c55e"
                fill="rgba(34,197,94,0.16)"
                strokeWidth={2}
                isAnimationActive={false}
              />
              <Line
                yAxisId="ele"
                type="monotone"
                dataKey="eleRaw"
                name={t.route3d.rawEle}
                stroke="#64748b"
                strokeDasharray="3 3"
                dot={false}
                isAnimationActive={false}
              />
              <Line
                yAxisId="spd"
                type="monotone"
                dataKey="speedKmh"
                name={t.route3d.speedKmh}
                stroke="#38bdf8"
                isAnimationActive={false}
                strokeWidth={2}
                dot={false}
              />
              {deviationSummary && deviationSubjectTrack?.key === primaryTrackKey && (
                <Line
                  yAxisId="dev"
                  type="monotone"
                  dataKey="deviationM"
                  name={t.route3d.deviationM}
                  stroke="#f97316"
                  isAnimationActive={false}
                  strokeWidth={2}
                  dot={false}
                />
              )}
            </ComposedChart>
          </ResponsiveContainer>
        </div>

        {/* Segment analyzer */}
        {primaryPoints.length > 2 && (
          <div
            style={{
              marginTop: 12,
              paddingTop: 12,
              borderTop: '1px solid var(--border)',
              display: 'flex',
              flexWrap: 'wrap',
              gap: 12,
              alignItems: 'center',
            }}
          >
            <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 13, fontWeight: 600 }}>
              <Activity size={15} color="#22c55e" />
              <span>{t.route3d.analyzeSplit}</span>
            </div>
            <label style={{ fontSize: 12, color: 'var(--muted)' }}>
              {t.route3d.from} ({formatDistance(primaryPoints[segStart]?.dist_m, locale)}):
              <input
                type="range"
                min={0}
                max={Math.max(0, primaryPoints.length - 2)}
                value={segStart}
                onChange={(e) => setSegStart(Math.min(Number(e.target.value), segEnd - 1))}
                style={{ marginLeft: 6, verticalAlign: 'middle' }}
              />
            </label>
            <label style={{ fontSize: 12, color: 'var(--muted)' }}>
              {t.route3d.to} ({formatDistance(primaryPoints[segEnd]?.dist_m, locale)}):
              <input
                type="range"
                min={1}
                max={Math.max(1, primaryPoints.length - 1)}
                value={segEnd}
                onChange={(e) => setSegEnd(Math.max(Number(e.target.value), segStart + 1))}
                style={{ marginLeft: 6, verticalAlign: 'middle' }}
              />
            </label>
            <button className="btn btn-sm btn-primary" onClick={handleComputeSegment}>
              {t.route3d.computeSplit}
            </button>

            {segStats && (
              <div className="mono" style={{ fontSize: 12.5, color: '#86efac' }}>
                {formatDistance(segStats.distance_m, locale)} · +{segStats.elevation_gain_m} {t.common.meterUnit} / -
                {segStats.elevation_loss_m} {t.common.meterUnit} · {t.overview.avg}{' '}
                {formatSpeedKmh(segStats.avg_speed_mps, locale)} · {t.training.max}{' '}
                {formatSpeedKmh(segStats.max_speed_mps, locale)}
                {segStats.avg_hr ? ` · ${segStats.avg_hr} ${t.common.bpmUnit}` : ''}
              </div>
            )}
          </div>
        )}
      </div>
    </>
  );
}
