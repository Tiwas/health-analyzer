import { useEffect, useMemo, useRef, useState } from 'react';
import maplibregl from 'maplibre-gl';
import {
  Activity,
  Eye,
  LocateFixed,
  Mountain,
  Pause,
  Play,
  RotateCcw,
  SlidersHorizontal,
  Sparkles,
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
import { useTerrainFollowCamera, type AvoidOffset } from '../hooks/useTerrainFollowCamera';
import { useTrackReplay } from '../hooks/useTrackReplay';
import { formatStructuredMessage, LOCALES, useI18n } from '../i18n';
import type { ActivityDetail, ActivitySummary, TrackPoint } from '../types/garmin';
import { formatDateTime, formatDistance, formatDuration, formatPace, formatSpeedKmh } from '../utils/format';
import { buildMapStyle, MAP_LAYERS, type MapLayerKey } from '../utils/mapStyles';

interface RouteViewer3DProps {
  activities: ActivitySummary[];
  selectedActivityId: number | null;
  onSelectActivityId: (id: number) => void;
  privacyMode: boolean | null;
}

type ColorBy = 'speed' | 'hr' | 'elevation' | 'grade' | 'track';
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

function buildColoredSegmentsGeoJson(points: TrackPoint[], colorBy: ColorBy, fixedColor: string) {
  if (points.length < 2) return { type: 'FeatureCollection' as const, features: [] };

  const simplified = simplifyTrackPoints(points, 1800);
  if (colorBy === 'track') {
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
  const replayBaseZoomRef = useRef<number | null>(null);
  const autoCameraMoveRef = useRef(false);
  const scrubFollowRef = useRef(false);
  const prevAvoidOffsetRef = useRef<AvoidOffset>({ bearingOffset: 0, zoomDelta: 0, pitch: 52 });
  const playingRef = useRef(playing);
  playingRef.current = playing;
  const is3DRef = useRef(is3D);
  is3DRef.current = is3D;

  const loadDetail = async (id: number) => {
    const d = await api.getActivity(id, privacyMode);
    setDetail(d);
    setHiddenTracks({});
    setHoverIdx(0);
    setPlaying(false);
    const primaryPts = d.tracks[0]?.snapped_points || d.tracks[0]?.points || [];
    setSegStart(0);
    setSegEnd(Math.max(0, primaryPts.length - 1));
    setSegStats(null);
  };

  useEffect(() => {
    if (activeId) {
      loadDetail(activeId);
    }
  }, [activeId, privacyMode]);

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
    map.fitBounds(bounds, {
      padding: { top: 85, bottom: 60, left: 60, right: 60 },
      pitch: targetPitch,
      bearing: targetBearing,
      maxZoom: 17,
      duration: immediate ? 0 : 500,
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
      map.easeTo({ pitch: is3D ? 52 : 0, duration: 400 });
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
    if (!map || !detail || !styleReadyRef.current) return;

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
        const effectiveColorMode: ColorBy =
          detail.tracks.length > 1 && idx > 0 ? 'track' : colorBy;
        map.addSource(srcId, {
          type: 'geojson',
          data: buildColoredSegmentsGeoJson(pts, effectiveColorMode, trk.color),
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
      const fitKey = `${detail.id}:${privacyMode ? 1 : 0}:${useSnapped ? 1 : 0}:${hiddenKey}`;
      if (lastFittedKeyRef.current !== fitKey) {
        const immediate = !hasFittedOnceRef.current;
        hasFittedOnceRef.current = true;
        lastFittedKeyRef.current = fitKey;
        fitToBounds(targetBounds, immediate);
      }
    }
  }, [detail, colorBy, useSnapped, showRawGhost, hiddenTracks, hiddenWptCats, styleTick, privacyMode, is3D]);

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
    replayBaseZoomRef,
    prevAvoidOffsetRef,
    autoCameraMoveRef,
    hoverIdx,
    primaryPoints,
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
    const count = total > maxChartPts ? maxChartPts : total;
    const step = total > maxChartPts ? (total - 1) / (count - 1) : 1;
    const out: {
      idx: number;
      distKm: number;
      eleRaw: number | null;
      eleCorr: number | null;
      speedKmh: number | null;
      hr: number | null;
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
        eleCorr: p.ele_corrected ?? p.ele_raw,
        speedKmh: p.speed_mps != null ? Number((p.speed_mps * 3.6).toFixed(1)) : null,
        hr: p.hr,
      });
    }
    return out;
  }, [primaryPoints]);

  const activePoint = primaryPoints[hoverIdx];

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
    if (primaryPoints.length >= 2 && colorBy !== 'track') {
      const vals = primaryPoints
        .map((p) => metricForColorBy(p, colorBy))
        .filter((v): v is number => v !== null && Number.isFinite(v));
      if (vals.length) {
        const { min: minV, max: maxV } = computeMinMax(vals);
        if (maxV - minV > 0.001) {
          const intl = LOCALES[locale].intlLocale;
          const fmtNum = (n: number, digits: number) =>
            n.toLocaleString(intl, { minimumFractionDigits: digits, maximumFractionDigits: digits });
          if (colorBy === 'speed') scaleLabel = `${fmtNum(minV, 1)} – ${fmtNum(maxV, 1)} ${t.common.speedUnit}`;
          else if (colorBy === 'elevation') scaleLabel = `${Math.round(minV)} – ${Math.round(maxV)} ${t.common.meterUnit}`;
          else if (colorBy === 'hr') scaleLabel = `${Math.round(minV)} – ${Math.round(maxV)} ${t.common.bpmUnit}`;
          else if (colorBy === 'grade') scaleLabel = `${fmtNum(minV, 1)}% – ${fmtNum(maxV, 1)}%`;
        }
      }
    }

    return { counts, scaleLabel };
  }, [detail, hiddenTracks, useSnapped, primaryPoints, colorBy, locale, t]);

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
                    mapRef.current?.easeTo({ pitch: nextPitch, duration: 350 });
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
                  mapRef.current?.easeTo({ bearing: 0, duration: 300 });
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
                        background: 'linear-gradient(90deg, #38bdf8 0%, #22c55e 33%, #facc15 66%, #ef4444 100%)',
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
              <Tooltip
                contentStyle={{ background: '#111921', border: '1px solid #233140', borderRadius: 10 }}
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
