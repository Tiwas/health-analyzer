import { useEffect, useMemo, useRef, useState } from 'react';
import maplibregl from 'maplibre-gl';
import {
  Download,
  ExternalLink,
  LocateFixed,
  MapPin,
  Mountain,
  Move,
  Plus,
  Redo2,
  RefreshCw,
  Save,
  Scissors,
  Search,
  Send,
  Spline,
  Trash2,
  Undo2,
  Upload,
  Usb,
  X,
} from 'lucide-react';
import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { api } from '../api/client';
import { APP_CONFIG } from '../config/app';
import { formatStructuredMessage, useI18n } from '../i18n';
import type {
  ActivitySummary,
  PlannedRoute,
  RouteAnchor,
  RouteSegment,
  SegmentMode,
  SystemStatus,
} from '../types/garmin';
import { formatDistance, formatDuration } from '../utils/format';
import { haversineMeters } from '../utils/geo';
import {
  formatGeolocationError,
  getBrowserGeolocationEnabled,
  getBrowserPosition,
} from '../utils/locationPref';
import { buildMapStyle, MAP_LAYERS, type MapLayerKey } from '../utils/mapStyles';

type PlannerTool = 'draw' | 'curve' | 'split' | 'offset' | 'delete';

interface PlannerState {
  anchors: RouteAnchor[];
  segments: RouteSegment[];
}

function uid(prefix: string): string {
  return `${prefix}_${Math.random().toString(36).slice(2, 9)}`;
}

function sampleQuadraticBezier(
  p0: [number, number],
  ctrl: [number, number],
  p1: [number, number],
  steps = 22,
): number[][] {
  const out: number[][] = [];
  for (let i = 0; i <= steps; i++) {
    const t = i / steps;
    const u = 1 - t;
    const lon = u * u * p0[0] + 2 * u * t * ctrl[0] + t * t * p1[0];
    const lat = u * u * p0[1] + 2 * u * t * ctrl[1] + t * t * p1[1];
    out.push([Number(lon.toFixed(7)), Number(lat.toFixed(7))]);
  }
  return out;
}

function segmentDistance(coords: number[][]): number {
  let d = 0;
  for (let i = 1; i < coords.length; i++) {
    d += haversineMeters(coords[i - 1][1], coords[i - 1][0], coords[i][1], coords[i][0]);
  }
  return Math.round(d);
}

function closestPointOnSegment(
  clickLon: number,
  clickLat: number,
  aLon: number,
  aLat: number,
  bLon: number,
  bLat: number,
): { lon: number; lat: number; distSq: number; t: number } {
  const dx = bLon - aLon;
  const dy = bLat - aLat;
  const lenSq = dx * dx + dy * dy;
  if (lenSq === 0) {
    return { lon: aLon, lat: aLat, distSq: (clickLon - aLon) ** 2 + (clickLat - aLat) ** 2, t: 0 };
  }
  const t = Math.max(0.05, Math.min(0.95, ((clickLon - aLon) * dx + (clickLat - aLat) * dy) / lenSq));
  const projLon = aLon + t * dx;
  const projLat = aLat + t * dy;
  return {
    lon: projLon,
    lat: projLat,
    distSq: (clickLon - projLon) ** 2 + (clickLat - projLat) ** 2,
    t,
  };
}

interface RoutePlannerProps {
  status?: SystemStatus | null;
  activities?: ActivitySummary[];
  onRefreshAll?: () => Promise<void>;
}

export function RoutePlanner({ status, activities = [], onRefreshAll }: RoutePlannerProps) {
  const { t, locale, fmt } = useI18n();
  const [savedRoutes, setSavedRoutes] = useState<PlannedRoute[]>([]);
  const [editingId, setEditingId] = useState<number | undefined>(undefined);
  const [routeName, setRouteName] = useState(t.planner.defaultName);
  const [profile, setProfile] = useState<'trail' | 'bicycle' | 'road' | 'offpiste'>('trail');

  const [tool, setTool] = useState<PlannerTool>('draw');
  const [drawMode, setDrawMode] = useState<SegmentMode>('freehand');
  const [layerKey, setLayerKey] = useState<MapLayerKey>('kartverket_topo');
  const [is3D, setIs3D] = useState(false);

  const [state, setState] = useState<PlannerState>({ anchors: [], segments: [] });
  const [history, setHistory] = useState<PlannerState[]>([]);
  const [redoStack, setRedoStack] = useState<PlannerState[]>([]);

  const [elevationProfile, setElevationProfile] = useState<{ dist_m: number; ele: number | null }[]>([]);
  const [elevStats, setElevStats] = useState<{ gain: number; loss: number }>({ gain: 0, loss: 0 });
  const [statusMsg, setStatusMsg] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const [searchQuery, setSearchQuery] = useState('');
  const [searchResults, setSearchResults] = useState<
    { label: string; subtitle: string; lat: number; lon: number; source: string }[]
  >([]);
  const [searchBusy, setSearchBusy] = useState(false);
  const [geoBusy, setGeoBusy] = useState(false);
  const [garminModalOpen, setGarminModalOpen] = useState(false);
  const [garminScanning, setGarminScanning] = useState(false);
  const [garminSending, setGarminSending] = useState(false);
  const [garminDevices, setGarminDevices] = useState<
    { id: string; name: string; mount_path: string; target_dir: string; kind: 'newfiles' | 'gpx' }[]
  >([]);
  const [garminLinks, setGarminLinks] = useState({
    connect: 'https://connect.garmin.com/modern/courses',
    explore: 'https://explore.garmin.com/',
  });
  const [garminModalMsg, setGarminModalMsg] = useState<{ kind: 'ok' | 'err'; text: string } | null>(null);
  const [garminUsbSupported, setGarminUsbSupported] = useState(true);

  const mapContainerRef = useRef<HTMLDivElement | null>(null);
  const mapRef = useRef<maplibregl.Map | null>(null);
  const markersRef = useRef<maplibregl.Marker[]>([]);
  const styleReadyRef = useRef(false);
  const [styleTick, setStyleTick] = useState(0);
  const prevStyleCfgRef = useRef<{ layerKey: MapLayerKey; is3D: boolean }>({ layerKey, is3D });
  const initialCenteredRef = useRef(false);
  const importInputRef = useRef<HTMLInputElement | null>(null);

  // Keep latest state/tool refs for map click handler
  const stateRef = useRef(state);
  stateRef.current = state;
  const toolRef = useRef(tool);
  toolRef.current = tool;
  const drawModeRef = useRef(drawMode);
  drawModeRef.current = drawMode;

  const commitState = (next: PlannerState) => {
    setHistory((h) => [...h.slice(-30), stateRef.current]);
    setRedoStack([]);
    setState(next);
  };

  const handleUndo = () => {
    if (!history.length) return;
    const prev = history[history.length - 1];
    setRedoStack((r) => [...r, state]);
    setHistory((h) => h.slice(0, -1));
    setState(prev);
  };

  const handleRedo = () => {
    if (!redoStack.length) return;
    const nxt = redoStack[redoStack.length - 1];
    setHistory((h) => [...h, state]);
    setRedoStack((r) => r.slice(0, -1));
    setState(nxt);
  };

  const loadSaved = async () => {
    const list = await api.listPlannedRoutes();
    setSavedRoutes(list);
  };

  useEffect(() => {
    loadSaved();
  }, []);

  const flatCoordinates = useMemo(() => {
    const coords: number[][] = [];
    state.segments.forEach((seg, idx) => {
      const pts = seg.coordinates;
      if (!pts.length) return;
      const start = idx === 0 ? 0 : 1;
      for (let i = start; i < pts.length; i++) {
        coords.push(pts[i]);
      }
    });
    return coords;
  }, [state.segments]);

  const totalDistanceM = useMemo(
    () => state.segments.reduce((acc, s) => acc + (s.distance_m || segmentDistance(s.coordinates)), 0),
    [state.segments],
  );

  const estimatedDurationSec = useMemo(() => {
    const speedMps = profile === 'bicycle' ? 5.2 : profile === 'road' ? 12.0 : 1.35;
    return Math.round(totalDistanceM / speedMps + elevStats.gain * 4.5);
  }, [totalDistanceM, elevStats.gain, profile]);

  const buildSegmentBetween = async (
    fromAnchor: RouteAnchor,
    toAnchor: RouteAnchor,
    mode: SegmentMode,
    controlPoint: [number, number] | null = null,
    existingId?: string,
    routeAnchors?: RouteAnchor[],
  ): Promise<RouteSegment> => {
    const p0: [number, number] = [fromAnchor.lon, fromAnchor.lat];
    const p1: [number, number] = [toAnchor.lon, toAnchor.lat];

    if (mode === 'trail' || mode === 'bicycle' || mode === 'road') {
      const boundsSource = routeAnchors && routeAnchors.length >= 2 ? routeAnchors : stateRef.current.anchors;
      const firstAnc = boundsSource[0] ?? fromAnchor;
      const lastAnc = boundsSource[boundsSource.length - 1] ?? toAnchor;
      const routeStart: [number, number] = [firstAnc.lon, firstAnc.lat];
      const routeEnd: [number, number] = [lastAnc.lon, lastAnc.lat];
      const res = await api.snapSegment([p0, p1], mode, routeStart, routeEnd);
      return {
        id: existingId || uid('seg'),
        from_anchor_id: fromAnchor.id,
        to_anchor_id: toAnchor.id,
        mode,
        control_point: null,
        coordinates: res.coordinates,
        distance_m: res.distance_m,
        snapped: res.snapped,
      };
    }

    if (mode === 'curve' && controlPoint) {
      const coords = sampleQuadraticBezier(p0, controlPoint, p1);
      return {
        id: existingId || uid('seg'),
        from_anchor_id: fromAnchor.id,
        to_anchor_id: toAnchor.id,
        mode: 'curve',
        control_point: controlPoint,
        coordinates: coords,
        distance_m: segmentDistance(coords),
        snapped: false,
      };
    }

    const coords = [p0, p1];
    return {
      id: existingId || uid('seg'),
      from_anchor_id: fromAnchor.id,
      to_anchor_id: toAnchor.id,
      mode: 'freehand',
      control_point: null,
      coordinates: coords,
      distance_m: segmentDistance(coords),
      snapped: false,
    };
  };

  // Remove a specific anchor and cleanly reconnect surrounding anchors
  const removeAnchor = async (anchorId: string) => {
    const cur = stateRef.current;
    const idx = cur.anchors.findIndex((a) => a.id === anchorId);
    if (idx === -1) return;

    const nextAnchors = cur.anchors.filter((a) => a.id !== anchorId);
    let nextSegments: RouteSegment[] = [];

    if (nextAnchors.length >= 2) {
      if (idx === 0) {
        nextSegments = cur.segments.slice(1);
      } else if (idx === cur.anchors.length - 1) {
        nextSegments = cur.segments.slice(0, -1);
      } else {
        const prevAnc = cur.anchors[idx - 1];
        const nextAnc = cur.anchors[idx + 1];
        const prevSeg = cur.segments[idx - 1];
        const bridgeMode: SegmentMode =
          prevSeg?.mode === 'curve' ? 'freehand' : prevSeg?.mode || 'freehand';
        setBusy(true);
        try {
          const bridgeSeg = await buildSegmentBetween(prevAnc, nextAnc, bridgeMode, null, undefined, nextAnchors);
          nextSegments = [
            ...cur.segments.slice(0, idx - 1),
            bridgeSeg,
            ...cur.segments.slice(idx + 1),
          ];
        } finally {
          setBusy(false);
        }
      }
    }

    commitState({ anchors: nextAnchors, segments: nextSegments });
    setStatusMsg(t.planner.pointRemoved);
  };

  // Append a new anchor (used by map click and location search)
  const appendAnchorAt = async (lon: number, lat: number, label?: string) => {
    initialCenteredRef.current = true;
    const cur = stateRef.current;
    const activeMode = drawModeRef.current;
    const newAnchor: RouteAnchor = {
      id: uid('anc'),
      lat: Number(lat.toFixed(6)),
      lon: Number(lon.toFixed(6)),
      label: label || `WP${cur.anchors.length + 1}`,
    };

    if (cur.anchors.length === 0) {
      commitState({ anchors: [newAnchor], segments: [] });
      return;
    }

    const prevAnchor = cur.anchors[cur.anchors.length - 1];
    setBusy(true);
    try {
      const seg = await buildSegmentBetween(prevAnchor, newAnchor, activeMode, null, undefined, [...cur.anchors, newAnchor]);
      commitState({
        anchors: [...cur.anchors, newAnchor],
        segments: [...cur.segments, seg],
      });
    } finally {
      setBusy(false);
    }
  };

  // Handle adding anchor on map click or splitting closest vector
  const handleMapClick = async (lon: number, lat: number) => {
    const cur = stateRef.current;
    const activeTool = toolRef.current;

    if (activeTool === 'split') {
      if (cur.segments.length === 0) return;
      let bestSegIdx = -1;
      let bestProj = { lon, lat, distSq: Infinity, t: 0.5 };
      cur.segments.forEach((seg, idx) => {
        const a = cur.anchors.find((x) => x.id === seg.from_anchor_id);
        const b = cur.anchors.find((x) => x.id === seg.to_anchor_id);
        if (!a || !b) return;
        const proj = closestPointOnSegment(lon, lat, a.lon, a.lat, b.lon, b.lat);
        if (proj.distSq < bestProj.distSq) {
          bestProj = proj;
          bestSegIdx = idx;
        }
      });

      if (bestSegIdx >= 0) {
        const targetSeg = cur.segments[bestSegIdx];
        const aFrom = cur.anchors.find((x) => x.id === targetSeg.from_anchor_id)!;
        const aTo = cur.anchors.find((x) => x.id === targetSeg.to_anchor_id)!;
        const newAnchor: RouteAnchor = {
          id: uid('anc'),
          lat: Number(bestProj.lat.toFixed(6)),
          lon: Number(bestProj.lon.toFixed(6)),
          label: `P${cur.anchors.length + 1}`,
        };

        const insertAnchorIdx = cur.anchors.findIndex((x) => x.id === aTo.id);
        const nextAnchors = [
          ...cur.anchors.slice(0, insertAnchorIdx),
          newAnchor,
          ...cur.anchors.slice(insertAnchorIdx),
        ];

        const seg1 = await buildSegmentBetween(
          aFrom,
          newAnchor,
          targetSeg.mode === 'curve' ? 'freehand' : targetSeg.mode,
        );
        const seg2 = await buildSegmentBetween(
          newAnchor,
          aTo,
          targetSeg.mode === 'curve' ? 'freehand' : targetSeg.mode,
        );
        const nextSegments = [
          ...cur.segments.slice(0, bestSegIdx),
          seg1,
          seg2,
          ...cur.segments.slice(bestSegIdx + 1),
        ];
        commitState({ anchors: nextAnchors, segments: nextSegments });
        setStatusMsg(t.planner.splitMsg);
      }
      return;
    }

    if (activeTool !== 'draw') return;
    await appendAnchorAt(lon, lat);
  };

  // Keyboard shortcuts 1-4 to switch line mode mid-route without interrupting drawing
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName?.toLowerCase();
      if (tag === 'input' || tag === 'textarea' || tag === 'select') return;
      if (e.key === '1') setDrawMode('freehand');
      else if (e.key === '2') setDrawMode('trail');
      else if (e.key === '3') setDrawMode('bicycle');
      else if (e.key === '4') setDrawMode('road');
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);

  const handleSearchLocation = async (e?: React.FormEvent) => {
    e?.preventDefault();
    if (!searchQuery.trim()) return;
    setSearchBusy(true);
    try {
      const hits = await api.geocode(searchQuery.trim());
      setSearchResults(hits);
      if (hits.length === 0) {
        setStatusMsg(t.planner.noLocationHits);
      } else if (hits.length === 1 && hits[0].source === 'coordinates') {
        initialCenteredRef.current = true;
        mapRef.current?.flyTo({ center: [hits[0].lon, hits[0].lat], zoom: 13 });
      }
    } catch (err) {
      setStatusMsg((err as Error).message);
    } finally {
      setSearchBusy(false);
    }
  };

  const coarsenHomeCenter = (lon: number, lat: number): [number, number] => [
    Math.round(lon * 100) / 100,
    Math.round(lat * 100) / 100,
  ];

  // Init MapLibre
  useEffect(() => {
    if (!mapContainerRef.current) return;
    styleReadyRef.current = false;
    const homeLat = status?.privacy_settings?.home_lat;
    const homeLon = status?.privacy_settings?.home_lon;
    const initCenter: [number, number] =
      homeLat != null && homeLon != null ? coarsenHomeCenter(homeLon, homeLat) : [10.66, 60.0];

    const map = new maplibregl.Map({
      container: mapContainerRef.current,
      style: buildMapStyle(layerKey, is3D),
      center: initCenter,
      zoom: 12,
      pitch: is3D ? 50 : 0,
      maxPitch: 85,
      fadeDuration: 0,
      maxTileCacheSize: 80,
    });
    map.addControl(new maplibregl.NavigationControl({ visualizePitch: true }), 'bottom-right');
    map.on('style.load', () => {
      styleReadyRef.current = true;
      setStyleTick((n) => n + 1);
    });
    map.on('movestart', (e) => {
      if (e.originalEvent) {
        initialCenteredRef.current = true;
      }
    });
    map.on('click', (e) => {
      handleMapClick(e.lngLat.lng, e.lngLat.lat);
    });
    mapRef.current = map;

    return () => {
      styleReadyRef.current = false;
      markersRef.current.forEach((m) => m.remove());
      map.remove();
      mapRef.current = null;
    };
  }, []);

  // Resolve smart initial center for new routes (browser opt-in -> home zone -> latest GPS track -> default)
  useEffect(() => {
    let cancelled = false;
    const canAutoCenter = () =>
      !cancelled && !initialCenteredRef.current && stateRef.current.anchors.length === 0 && !editingId;

    const resolveStartCenter = async () => {
      if (!canAutoCenter()) return;
      const map = mapRef.current;
      if (!map) return;

      if (getBrowserGeolocationEnabled()) {
        try {
          const pos = await getBrowserPosition();
          if (canAutoCenter()) {
            initialCenteredRef.current = true;
            map.jumpTo({ center: [pos.lon, pos.lat], zoom: 12.5 });
            return;
          }
        } catch {
          // Fall through cleanly to home zone / latest GPS activity
        }
      }

      const homeLat = status?.privacy_settings?.home_lat;
      const homeLon = status?.privacy_settings?.home_lon;
      if (homeLat != null && homeLon != null && canAutoCenter()) {
        initialCenteredRef.current = true;
        map.jumpTo({
          center: coarsenHomeCenter(homeLon, homeLat),
          zoom: 12,
        });
        return;
      }

      const latestGps = activities.find((a) => a.has_gps);
      if (latestGps && canAutoCenter()) {
        try {
          const detail = await api.getActivity(latestGps.id);
          const firstPt = detail.tracks?.[0]?.points?.find(
            (p) => Number.isFinite(p.lon) && Number.isFinite(p.lat),
          );
          if (firstPt && canAutoCenter()) {
            initialCenteredRef.current = true;
            map.jumpTo({ center: [firstPt.lon, firstPt.lat], zoom: 12 });
          }
        } catch {
          // Ignore and keep default center
        }
      }
    };
    resolveStartCenter();
    return () => {
      cancelled = true;
    };
  }, [status?.privacy_settings?.home_lat, status?.privacy_settings?.home_lon, activities]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    const prev = prevStyleCfgRef.current;
    if (prev.layerKey === layerKey && prev.is3D === is3D) return;
    prevStyleCfgRef.current = { layerKey, is3D };
    styleReadyRef.current = false;
    map.setStyle(buildMapStyle(layerKey, is3D));
    map.easeTo({ pitch: is3D ? 50 : 0, duration: 350 });
  }, [layerKey, is3D]);

  // Render route segments + interactive anchor/curve/offset markers
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !styleReadyRef.current) return;

    const syncMapObjects = () => {
      const style = map.getStyle();
      if (style?.layers) {
        for (const l of style.layers) {
          if (l.id.startsWith('plan-')) map.removeLayer(l.id);
        }
      }
      if (style?.sources) {
        for (const s of Object.keys(style.sources)) {
          if (s.startsWith('plan-')) map.removeSource(s);
        }
      }
      markersRef.current.forEach((m) => m.remove());
      markersRef.current = [];

      // Draw each segment with color based on mode
      const features = state.segments.map((seg) => ({
        type: 'Feature' as const,
        properties: {
          color:
            seg.mode === 'trail'
              ? '#22c55e'
              : seg.mode === 'bicycle'
                ? '#38bdf8'
                : seg.mode === 'road'
                  ? '#a78bfa'
                  : seg.mode === 'curve'
                    ? '#f97316'
                    : '#facc15',
        },
        geometry: {
          type: 'LineString' as const,
          coordinates: seg.coordinates.map((c) => [c[0], c[1]]),
        },
      }));

      map.addSource('plan-route-src', {
        type: 'geojson',
        data: { type: 'FeatureCollection', features },
      });
      map.addLayer({
        id: 'plan-route-line',
        type: 'line',
        source: 'plan-route-src',
        layout: { 'line-cap': 'round', 'line-join': 'round' },
        paint: {
          'line-color': ['get', 'color'],
          'line-width': 4.5,
          'line-opacity': 0.92,
        },
      });

      // Anchor markers (draggable, click in delete mode or right-click to remove)
      state.anchors.forEach((anc, idx) => {
        const el = document.createElement('div');
        el.style.width = '18px';
        el.style.height = '18px';
        el.style.borderRadius = '50%';
        el.style.background =
          tool === 'delete'
            ? '#ef4444'
            : idx === 0
              ? '#22c55e'
              : idx === state.anchors.length - 1
                ? '#ef4444'
                : '#ffffff';
        el.style.border = '3px solid #0a0f14';
        el.style.cursor = tool === 'delete' ? 'pointer' : 'grab';
        el.style.boxShadow = '0 2px 8px rgba(0,0,0,0.5)';
        el.title = `${anc.label} (${t.planner.markerTooltip})`;

        el.addEventListener('contextmenu', (ev) => {
          ev.preventDefault();
          ev.stopPropagation();
          removeAnchor(anc.id);
        });
        el.addEventListener('click', (ev) => {
          if (toolRef.current === 'delete') {
            ev.preventDefault();
            ev.stopPropagation();
            removeAnchor(anc.id);
          }
        });

        const marker = new maplibregl.Marker({ element: el, draggable: tool !== 'delete' })
          .setLngLat([anc.lon, anc.lat])
          .addTo(map);

        marker.on('dragend', async () => {
          const ll = marker.getLngLat();
          const cur = stateRef.current;
          const nextAnchors = cur.anchors.map((a) =>
            a.id === anc.id ? { ...a, lat: Number(ll.lat.toFixed(6)), lon: Number(ll.lng.toFixed(6)) } : a,
          );
          const nextSegments = await Promise.all(
            cur.segments.map(async (seg) => {
              if (seg.from_anchor_id !== anc.id && seg.to_anchor_id !== anc.id) return seg;
              const aFrom = nextAnchors.find((x) => x.id === seg.from_anchor_id)!;
              const aTo = nextAnchors.find((x) => x.id === seg.to_anchor_id)!;
              return buildSegmentBetween(aFrom, aTo, seg.mode, seg.control_point, seg.id, nextAnchors);
            }),
          );
          commitState({ anchors: nextAnchors, segments: nextSegments });
        });

        markersRef.current.push(marker);
      });

      // Midpoint handles for Curve (arc pull) or Offset (parallel straight translation without bending!)
      if (tool === 'curve' || tool === 'offset') {
        state.segments.forEach((seg, segIdx) => {
          const aFrom = state.anchors.find((x) => x.id === seg.from_anchor_id);
          const aTo = state.anchors.find((x) => x.id === seg.to_anchor_id);
          if (!aFrom || !aTo) return;

          const midLon = seg.control_point
            ? seg.control_point[0]
            : (aFrom.lon + aTo.lon) / 2;
          const midLat = seg.control_point
            ? seg.control_point[1]
            : (aFrom.lat + aTo.lat) / 2;

          const handle = document.createElement('div');
          handle.style.width = '14px';
          handle.style.height = '14px';
          handle.style.transform = 'rotate(45deg)';
          handle.style.background = tool === 'curve' ? '#f97316' : '#38bdf8';
          handle.style.border = '2px solid #0a0f14';
          handle.style.cursor = 'move';
          handle.title = tool === 'curve' ? t.planner.curveHandleHint : t.planner.offsetHandleHint;

          const m = new maplibregl.Marker({ element: handle, draggable: true })
            .setLngLat([midLon, midLat])
            .addTo(map);

          m.on('dragend', async () => {
            const ll = m.getLngLat();
            const cur = stateRef.current;
            const targetSeg = cur.segments[segIdx];
            if (!targetSeg) return;
            const fAnc = cur.anchors.find((x) => x.id === targetSeg.from_anchor_id);
            const tAnc = cur.anchors.find((x) => x.id === targetSeg.to_anchor_id);
            if (!fAnc || !tAnc) return;

            if (tool === 'curve') {
              const updatedSeg = await buildSegmentBetween(
                fAnc,
                tAnc,
                'curve',
                [Number(ll.lng.toFixed(6)), Number(ll.lat.toFixed(6))],
                targetSeg.id,
              );
              const nextSegs = cur.segments.map((s, i) => (i === segIdx ? updatedSeg : s));
              commitState({ anchors: cur.anchors, segments: nextSegs });
              setStatusMsg(t.planner.arcMsg);
            } else {
              // Parallel/orthogonal straight offset:
              // Subdivide into 2 hinge anchors shifted by the drag delta so lines remain straight vectors!
              const baseMidLon = (fAnc.lon + tAnc.lon) / 2;
              const baseMidLat = (fAnc.lat + tAnc.lat) / 2;
              const dLon = ll.lng - baseMidLon;
              const dLat = ll.lat - baseMidLat;

              const p1: RouteAnchor = {
                id: uid('anc'),
                lon: Number((fAnc.lon + (tAnc.lon - fAnc.lon) * 0.25 + dLon).toFixed(6)),
                lat: Number((fAnc.lat + (tAnc.lat - fAnc.lat) * 0.25 + dLat).toFixed(6)),
                label: `K${cur.anchors.length + 1}`,
              };
              const p2: RouteAnchor = {
                id: uid('anc'),
                lon: Number((fAnc.lon + (tAnc.lon - fAnc.lon) * 0.75 + dLon).toFixed(6)),
                lat: Number((fAnc.lat + (tAnc.lat - fAnc.lat) * 0.75 + dLat).toFixed(6)),
                label: `K${cur.anchors.length + 2}`,
              };

              const insertIdx = cur.anchors.findIndex((x) => x.id === tAnc.id);
              const nextAnchors = [
                ...cur.anchors.slice(0, insertIdx),
                p1,
                p2,
                ...cur.anchors.slice(insertIdx),
              ];
              const sA = await buildSegmentBetween(fAnc, p1, 'freehand');
              const sB = await buildSegmentBetween(p1, p2, 'freehand');
              const sC = await buildSegmentBetween(p2, tAnc, 'freehand');
              const nextSegs = [
                ...cur.segments.slice(0, segIdx),
                sA,
                sB,
                sC,
                ...cur.segments.slice(segIdx + 1),
              ];
              commitState({ anchors: nextAnchors, segments: nextSegs });
              setStatusMsg(t.planner.offsetMsg);
            }
          });

          markersRef.current.push(m);
        });
      }
    };

    syncMapObjects();
  }, [state, tool, styleTick]);

  const handleFetchElevation = async () => {
    if (flatCoordinates.length < 2) return;
    setBusy(true);
    try {
      const res = await api.getElevationProfile(flatCoordinates);
      setElevationProfile(res.profile);
      setElevStats({ gain: res.elevation_gain_m, loss: res.elevation_loss_m });
      setStatusMsg(fmt(t.planner.eleUpdated, { gain: res.elevation_gain_m, loss: res.elevation_loss_m }));
    } catch (e) {
      setStatusMsg(fmt(t.planner.eleError, { error: (e as Error).message }));
    } finally {
      setBusy(false);
    }
  };

  const handleToggleSegmentMode = async (segIdx: number, nextMode: SegmentMode) => {
    const cur = stateRef.current;
    const seg = cur.segments[segIdx];
    if (!seg) return;
    const fAnc = cur.anchors.find((x) => x.id === seg.from_anchor_id);
    const tAnc = cur.anchors.find((x) => x.id === seg.to_anchor_id);
    if (!fAnc || !tAnc) return;
    setBusy(true);
    try {
      const updated = await buildSegmentBetween(fAnc, tAnc, nextMode, null, seg.id);
      const latest = stateRef.current;
      commitState({
        anchors: latest.anchors,
        segments: latest.segments.map((s) => (s.id === seg.id ? updated : s)),
      });
    } catch (e) {
      setStatusMsg(fmt(t.common.errorPrefix, { error: (e as Error).message }));
    } finally {
      setBusy(false);
    }
  };

  const handleReverseRoute = async () => {
    if (state.anchors.length < 2) return;
    const revAnchors = state.anchors.slice().reverse();
    const revSegs: RouteSegment[] = [];
    for (let i = 0; i < revAnchors.length - 1; i++) {
      const origSeg = state.segments[state.segments.length - 1 - i];
      const mode: SegmentMode = origSeg?.mode || 'freehand';
      if ((mode === 'freehand' || mode === 'curve') && origSeg && origSeg.coordinates.length >= 2) {
        const reversedCoords = origSeg.coordinates.slice().reverse();
        revSegs.push({
          ...origSeg,
          id: uid('seg'),
          from_anchor_id: revAnchors[i].id,
          to_anchor_id: revAnchors[i + 1].id,
          coordinates: reversedCoords,
          distance_m: origSeg.distance_m || segmentDistance(reversedCoords),
        });
      } else {
        revSegs.push(
          await buildSegmentBetween(
            revAnchors[i],
            revAnchors[i + 1],
            mode,
            origSeg?.control_point || null,
            undefined,
            revAnchors,
          ),
        );
      }
    }
    commitState({ anchors: revAnchors, segments: revSegs });
    setElevStats((prev) => ({ gain: prev.loss, loss: prev.gain }));
    if (elevationProfile.length > 1) {
      const totalDist = elevationProfile[elevationProfile.length - 1].dist_m;
      setElevationProfile(
        elevationProfile
          .slice()
          .reverse()
          .map((p) => ({ ...p, dist_m: Number(Math.max(0, totalDist - p.dist_m).toFixed(1)) })),
      );
    }
  };

  const handleSaveRoute = async () => {
    if (state.anchors.length < 2) {
      setStatusMsg(t.planner.needTwoPoints);
      return;
    }
    setBusy(true);
    try {
      const payload: PlannedRoute = {
        name: routeName.trim() || t.planner.defaultName,
        description: `${state.anchors.length} ${t.training.points} · ${formatDistance(totalDistanceM, locale)}`,
        activity_profile: profile,
        anchors: state.anchors,
        segments: state.segments,
        coordinates: flatCoordinates,
        distance_m: totalDistanceM,
        elevation_gain_m: elevStats.gain,
        elevation_loss_m: elevStats.loss,
        estimated_duration_sec: estimatedDurationSec,
      };
      let warnings: import('../i18n').StructuredMessage[] = [];
      if (editingId) {
        const updated = await api.updatePlannedRoute(editingId, payload);
        warnings = updated.warnings || [];
        const warnSuffix = warnings.length
          ? ` (${warnings.map((w) => formatStructuredMessage(w, locale)).join('; ')})`
          : '';
        setStatusMsg(t.planner.routeUpdated + warnSuffix);
      } else {
        const created = await api.createPlannedRoute(payload);
        warnings = created.warnings || [];
        const warnSuffix = warnings.length
          ? ` (${warnings.map((w) => formatStructuredMessage(w, locale)).join('; ')})`
          : '';
        setEditingId(created.id);
        setStatusMsg(t.planner.routeSaved + warnSuffix);
      }
      await loadSaved();
      if (warnings.length && onRefreshAll) {
        await onRefreshAll();
      }
    } finally {
      setBusy(false);
    }
  };

  const buildCurrentRoutePayload = (): PlannedRoute => ({
    name: routeName.trim() || t.planner.defaultName,
    description: APP_CONFIG.appName,
    activity_profile: profile,
    anchors: state.anchors,
    segments: state.segments,
    coordinates: flatCoordinates,
    distance_m: totalDistanceM,
    elevation_gain_m: elevStats.gain,
    elevation_loss_m: elevStats.loss,
    estimated_duration_sec: estimatedDurationSec,
  });

  const handleExportGpx = async (): Promise<boolean> => {
    if (flatCoordinates.length < 2) return false;
    try {
      const payload = buildCurrentRoutePayload();
      const blob = await api.exportPreviewGpx(payload);
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `${(routeName || t.planner.defaultFileName).replace(/[^a-z0-9_-]+/gi, '_')}.gpx`;
      a.click();
      URL.revokeObjectURL(url);
      return true;
    } catch (err) {
      const msg = fmt(t.common.errorPrefix, { error: (err as Error).message });
      setStatusMsg(msg);
      setGarminModalMsg({ kind: 'err', text: msg });
      return false;
    }
  };

  const scanGarminDevices = async () => {
    setGarminScanning(true);
    setGarminModalMsg(null);
    try {
      const res = await api.listGarminDevices();
      setGarminDevices(res.devices);
      setGarminUsbSupported(res.usb_supported !== false);
      setGarminLinks({
        connect: res.garmin_connect_courses_url,
        explore: res.garmin_explore_url,
      });
    } catch (err) {
      setGarminModalMsg({ kind: 'err', text: fmt(t.common.errorPrefix, { error: (err as Error).message }) });
    } finally {
      setGarminScanning(false);
    }
  };

  const handleOpenGarminModal = () => {
    if (flatCoordinates.length < 2) return;
    setGarminModalOpen(true);
    scanGarminDevices();
  };

  const handleSendToGarminUsb = async (targetDir: string) => {
    if (flatCoordinates.length < 2) return;
    setGarminSending(true);
    setGarminModalMsg(null);
    try {
      const res = await api.sendRouteToGarmin(buildCurrentRoutePayload(), targetDir);
      const msg = fmt(t.planner.sendGarminUsbSent, { file: res.filename, device: res.device_name });
      setGarminModalMsg({ kind: 'ok', text: msg });
      setStatusMsg(msg);
    } catch (err) {
      setGarminModalMsg({ kind: 'err', text: fmt(t.common.errorPrefix, { error: (err as Error).message }) });
    } finally {
      setGarminSending(false);
    }
  };

  const handleDownloadAndOpenGarminWeb = async (target: 'connect' | 'explore') => {
    const ok = await handleExportGpx();
    if (!ok) return;
    const url = target === 'connect' ? garminLinks.connect : garminLinks.explore;
    const label = target === 'connect' ? 'Garmin Connect' : 'Garmin Explore';
    window.open(url, '_blank', 'noopener,noreferrer');
    const msg = fmt(t.planner.sendGarminWebDone, { target: label });
    setGarminModalMsg({ kind: 'ok', text: msg });
    setStatusMsg(msg);
  };

  const loadRouteIntoPlanner = (r: PlannedRoute) => {
    initialCenteredRef.current = true;
    setEditingId(r.id);
    setRouteName(r.name);
    setProfile(r.activity_profile);
    setState({ anchors: r.anchors, segments: r.segments });
    setHistory([]);
    setRedoStack([]);
    setElevationProfile([]);
    setElevStats({ gain: r.elevation_gain_m, loss: r.elevation_loss_m });
    if (r.coordinates.length && mapRef.current) {
      const bounds = new maplibregl.LngLatBounds();
      r.coordinates.forEach((c) => bounds.extend([c[0], c[1]]));
      mapRef.current.fitBounds(bounds, { padding: 70 });
    }
  };

  const handleJumpToMyLocation = async () => {
    setGeoBusy(true);
    setStatusMsg(null);
    try {
      const pos = await getBrowserPosition();
      initialCenteredRef.current = true;
      mapRef.current?.flyTo({ center: [pos.lon, pos.lat], zoom: 13 });
    } catch (e) {
      const errText = formatGeolocationError((e as Error).message, t);
      setStatusMsg(fmt(t.planner.myLocationErr, { error: errText }));
    } finally {
      setGeoBusy(false);
    }
  };

  const handleImportRouteFile = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    e.target.value = '';
    if (!file) return;
    setBusy(true);
    setStatusMsg(null);
    try {
      const res = await api.importRouteFile(file);
      initialCenteredRef.current = true;
      setEditingId(undefined);
      setRouteName(res.name || t.planner.defaultName);
      setProfile(res.activity_profile || 'trail');
      commitState({ anchors: res.anchors, segments: res.segments });
      setElevationProfile(res.elevation_profile || []);
      setElevStats({ gain: res.elevation_gain_m, loss: res.elevation_loss_m });
      if (res.coordinates.length && mapRef.current) {
        const bounds = new maplibregl.LngLatBounds();
        res.coordinates.forEach((c) => bounds.extend([c[0], c[1]]));
        mapRef.current.fitBounds(bounds, { padding: 70 });
      }
      const baseMsg = fmt(t.planner.importSuccess, {
        name: res.name || file.name,
        anchors: res.anchor_count,
        points: res.total_points,
      });
      const multiMsg =
        res.track_names.length > 1
          ? ` ${fmt(t.planner.importMultiTrack, {
              count: res.track_names.length,
              track: res.track_names[res.selected_track_index] || res.track_names[0],
            })}`
          : '';
      setStatusMsg(`${baseMsg}${multiMsg}`);
    } catch (err) {
      setStatusMsg(fmt(t.common.errorPrefix, { error: (err as Error).message }));
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <div className="page-header">
        <div>
          <h2 className="page-title">{t.planner.title}</h2>
          <p className="page-subtitle">{t.planner.subtitle}</p>
        </div>

        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
          <input
            ref={importInputRef}
            type="file"
            accept=".gpx,.kml,.kmz"
            style={{ display: 'none' }}
            onChange={handleImportRouteFile}
          />
          <button
            className="btn btn-sm"
            onClick={() => importInputRef.current?.click()}
            disabled={busy}
          >
            <Upload size={14} /> {t.planner.importBtn}
          </button>
          <button className="btn btn-sm" onClick={handleUndo} disabled={!history.length}>
            <Undo2 size={14} /> {t.planner.undo}
          </button>
          <button className="btn btn-sm" onClick={handleRedo} disabled={!redoStack.length}>
            <Redo2 size={14} /> {t.planner.redo}
          </button>
          <button className="btn btn-sm" onClick={handleReverseRoute} disabled={state.anchors.length < 2}>
            <RefreshCw size={14} /> {t.planner.reverse}
          </button>
          <button className="btn btn-sm" onClick={handleFetchElevation} disabled={busy || flatCoordinates.length < 2}>
            <Mountain size={14} /> {t.planner.elevationProfile}
          </button>
          <button className="btn btn-sm btn-primary" onClick={handleSaveRoute} disabled={busy}>
            <Save size={14} /> {t.planner.save}
          </button>
          <button className="btn btn-sm" onClick={handleExportGpx} disabled={flatCoordinates.length < 2}>
            <Download size={14} /> {t.planner.exportGpx}
          </button>
          <button
            className="btn btn-sm"
            style={{ borderColor: 'rgba(56, 189, 248, 0.55)', color: '#7dd3fc' }}
            onClick={handleOpenGarminModal}
            disabled={busy || flatCoordinates.length < 2}
          >
            <Send size={14} /> {t.planner.sendToGarmin}
          </button>
        </div>
      </div>

      {statusMsg && <div className="alert alert-info">{statusMsg}</div>}

      {/* Top toolbar */}
      <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center' }}>
          <form onSubmit={handleSearchLocation} style={{ display: 'flex', gap: 6, flex: '1 1 320px', position: 'relative' }}>
            <div style={{ position: 'relative', flex: 1, display: 'flex', alignItems: 'center' }}>
              <Search size={14} color="#8b9bb0" style={{ position: 'absolute', left: 10 }} />
              <input
                className="input"
                style={{ width: '100%', paddingLeft: 30 }}
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder={t.planner.searchPlaceholder}
              />
            </div>
            <button type="submit" className="btn btn-sm" disabled={searchBusy}>
              {t.planner.searchBtn}
            </button>
            <button
              type="button"
              className="btn btn-sm"
              disabled={geoBusy}
              onClick={handleJumpToMyLocation}
              title={t.planner.myLocation}
            >
              <LocateFixed size={13} />
              <span>{t.planner.myLocation}</span>
            </button>

            {searchResults.length > 0 && (
              <div
                className="card"
                style={{
                  position: 'absolute',
                  top: '100%',
                  left: 0,
                  right: 0,
                  marginTop: 6,
                  zIndex: 20,
                  padding: 6,
                  maxHeight: 260,
                  overflowY: 'auto',
                  boxShadow: '0 12px 30px rgba(0,0,0,0.6)',
                }}
              >
                {searchResults.map((hit, idx) => (
                  <div
                    key={`${hit.lat}-${hit.lon}-${idx}`}
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      alignItems: 'center',
                      gap: 8,
                      padding: '7px 9px',
                      borderRadius: 8,
                      borderBottom: idx < searchResults.length - 1 ? '1px solid var(--border)' : 'none',
                    }}
                  >
                    <div style={{ minWidth: 0 }}>
                      <div style={{ fontSize: 13, fontWeight: 600, display: 'flex', alignItems: 'center', gap: 5 }}>
                        <MapPin size={13} color="#22c55e" />
                        <span>{hit.label}</span>
                      </div>
                      <div style={{ fontSize: 11.5, color: 'var(--muted)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                        {hit.source === 'coordinates' ? t.planner.coordsWgs84 : hit.subtitle} · {hit.lat.toFixed(4)}, {hit.lon.toFixed(4)}
                      </div>
                    </div>
                    <div style={{ display: 'flex', gap: 4, flexShrink: 0 }}>
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={() => {
                          initialCenteredRef.current = true;
                          mapRef.current?.flyTo({ center: [hit.lon, hit.lat], zoom: 13 });
                          setSearchResults([]);
                        }}
                      >
                        {t.planner.goTo}
                      </button>
                      <button
                        type="button"
                        className="btn btn-sm btn-primary"
                        onClick={async () => {
                          initialCenteredRef.current = true;
                          mapRef.current?.flyTo({ center: [hit.lon, hit.lat], zoom: 13 });
                          await appendAnchorAt(hit.lon, hit.lat, hit.label);
                          setSearchResults([]);
                        }}
                      >
                        {t.planner.addWaypoint}
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </form>

          <input
            className="input"
            style={{ minWidth: 190 }}
            value={routeName}
            onChange={(e) => setRouteName(e.target.value)}
            placeholder={t.planner.routeNamePlaceholder}
          />

          <select
            className="select"
            value={profile}
            onChange={(e) => setProfile(e.target.value as PlannedRoute['activity_profile'])}
          >
            <option value="trail">{t.planner.profileTrail}</option>
            <option value="offpiste">{t.planner.profileOffpiste}</option>
            <option value="bicycle">{t.planner.profileBike}</option>
            <option value="road">{t.planner.profileRoad}</option>
          </select>
        </div>

        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center' }}>
          <div style={{ display: 'flex', gap: 4 }}>
            <button
              className={`btn btn-sm ${tool === 'draw' ? 'btn-active' : ''}`}
              onClick={() => setTool('draw')}
            >
              <Plus size={14} /> {t.planner.toolDraw}
            </button>
            <button
              className={`btn btn-sm ${tool === 'curve' ? 'btn-active' : ''}`}
              onClick={() => setTool('curve')}
            >
              <Spline size={14} /> {t.planner.toolCurve}
            </button>
            <button
              className={`btn btn-sm ${tool === 'split' ? 'btn-active' : ''}`}
              onClick={() => setTool('split')}
            >
              <Scissors size={14} /> {t.planner.toolSplit}
            </button>
            <button
              className={`btn btn-sm ${tool === 'offset' ? 'btn-active' : ''}`}
              onClick={() => setTool('offset')}
            >
              <Move size={14} /> {t.planner.toolOffset}
            </button>
            <button
              className={`btn btn-sm ${tool === 'delete' ? 'btn-active' : ''}`}
              onClick={() => setTool('delete')}
            >
              <Trash2 size={14} /> {t.planner.toolDelete}
            </button>
          </div>

          <div style={{ marginLeft: 'auto', display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }}>
            <span style={{ fontSize: 12, color: 'var(--muted)' }}>{t.planner.lineMode}</span>
            {(['freehand', 'trail', 'bicycle', 'road'] as const).map((m, idx) => (
              <button
                key={m}
                className={`btn btn-sm ${drawMode === m ? 'btn-active' : ''}`}
                onClick={() => {
                  setDrawMode(m);
                  if (tool !== 'draw') setTool('draw');
                }}
              >
                <span className="mono" style={{ fontSize: 11, opacity: 0.7 }}>{idx + 1}</span> {t.planner[m]}
              </button>
            ))}
          </div>
        </div>
        <div style={{ fontSize: 11.5, color: 'var(--muted)' }}>{t.planner.modeSwitchHint}</div>
      </div>

      <div className="grid-2" style={{ gridTemplateColumns: '2fr 1fr' }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          <div className="map-container" style={{ height: 500 }}>
            <div ref={mapContainerRef} style={{ width: '100%', height: '100%' }} />
            <div className="map-overlay-top">
              <div className="map-overlay-panel" style={{ fontSize: 12 }}>
                <span className="mono" style={{ fontWeight: 700 }}>{formatDistance(totalDistanceM, locale)}</span>
                <span>·</span>
                <span className="mono">
                  +{elevStats.gain} {t.common.meterUnit} / -{elevStats.loss} {t.common.meterUnit}
                </span>
                <span>·</span>
                <span className="mono">~{formatDuration(estimatedDurationSec, locale)}</span>
              </div>
              <div className="map-overlay-panel">
                <select
                  className="select"
                  style={{ padding: '4px 8px', fontSize: 12 }}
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
                  className={`btn btn-sm ${layerKey.startsWith('satellite') ? 'btn-active' : ''}`}
                  onClick={() =>
                    setLayerKey((prev) => (prev.startsWith('satellite') ? 'kartverket_topo' : 'satellite'))
                  }
                >
                  {layerKey.startsWith('satellite') ? t.planner.topoShort : t.planner.satelliteShort}
                </button>
                <button className={`btn btn-sm ${is3D ? 'btn-active' : ''}`} onClick={() => setIs3D((v) => !v)}>
                  3D
                </button>
              </div>
            </div>
          </div>

          {elevationProfile.length > 1 && (
            <div className="card">
              <div className="card-title">{t.planner.plannedProfileTitle}</div>
              <div style={{ width: '100%', height: 170 }}>
                <ResponsiveContainer>
                  <AreaChart
                    data={elevationProfile.map((p) => ({
                      km: Number((p.dist_m / 1000).toFixed(2)),
                      ele: p.ele,
                    }))}
                  >
                    <CartesianGrid stroke="#233140" strokeDasharray="3 3" />
                    <XAxis dataKey="km" stroke="#8b9bb0" fontSize={11} unit={` ${t.common.kmUnit}`} />
                    <YAxis stroke="#8b9bb0" fontSize={11} unit={` ${t.common.meterUnit}`} domain={['auto', 'auto']} />
                    <Tooltip
                      contentStyle={{ background: '#111921', border: '1px solid #233140', borderRadius: 10 }}
                    />
                    <Area
                      type="monotone"
                      dataKey="ele"
                      name={t.route3d.terrainEle}
                      stroke="#22c55e"
                      fill="rgba(34,197,94,0.2)"
                    />
                  </AreaChart>
                </ResponsiveContainer>
              </div>
            </div>
          )}
        </div>

        {/* Right panel: waypoints + segment editor + saved routes */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          {state.anchors.length > 0 && (
            <div className="card" style={{ maxHeight: 200, overflowY: 'auto' }}>
              <div className="card-title">
                <span>
                  {t.planner.anchorsTitle} ({state.anchors.length})
                </span>
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 5 }}>
                {state.anchors.map((anc, idx) => (
                  <div
                    key={anc.id}
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      alignItems: 'center',
                      gap: 8,
                      padding: '5px 8px',
                      background: 'var(--surface-2)',
                      borderRadius: 8,
                      fontSize: 12,
                    }}
                  >
                    <div style={{ minWidth: 0 }}>
                      <span style={{ fontWeight: 600 }}>
                        {idx + 1}. {anc.label}
                      </span>{' '}
                      <span className="mono" style={{ color: 'var(--muted)', fontSize: 11 }}>
                        ({anc.lat.toFixed(4)}, {anc.lon.toFixed(4)})
                      </span>
                    </div>
                    <button
                      type="button"
                      className="btn btn-sm"
                      style={{ padding: '3px 6px' }}
                      onClick={() => removeAnchor(anc.id)}
                      title={t.planner.toolDelete}
                    >
                      <Trash2 size={12} />
                    </button>
                  </div>
                ))}
              </div>
            </div>
          )}

          <div className="card" style={{ maxHeight: 280, overflowY: 'auto' }}>
            <div className="card-title">
              <span>
                {t.planner.segments} ({state.segments.length})
              </span>
              <button
                className="btn btn-sm"
                onClick={() => {
                  setEditingId(undefined);
                  commitState({ anchors: [], segments: [] });
                  setElevationProfile([]);
                }}
              >
                {t.planner.clear}
              </button>
            </div>
            {state.segments.length === 0 ? (
              <p style={{ fontSize: 12.5, color: 'var(--muted)', margin: 0 }}>{t.planner.emptyHint}</p>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 7 }}>
                {state.segments.map((seg, idx) => (
                  <div
                    key={seg.id}
                    style={{
                      background: 'var(--surface-2)',
                      padding: '8px 10px',
                      borderRadius: 9,
                      display: 'flex',
                      justifyContent: 'space-between',
                      alignItems: 'center',
                      gap: 8,
                    }}
                  >
                    <div style={{ fontSize: 12 }}>
                      <div style={{ fontWeight: 600 }}>
                        {t.planner.leg} {idx + 1}
                      </div>
                      <div className="mono" style={{ color: 'var(--muted)' }}>
                        {formatDistance(seg.distance_m, locale)} · {seg.mode}
                      </div>
                    </div>
                    <select
                      className="select"
                      style={{ padding: '4px 6px', fontSize: 11.5 }}
                      value={seg.mode === 'curve' ? 'freehand' : seg.mode}
                      onChange={(e) => handleToggleSegmentMode(idx, e.target.value as SegmentMode)}
                    >
                      <option value="freehand">{t.planner.freehand}</option>
                      <option value="trail">{t.planner.trail}</option>
                      <option value="bicycle">{t.planner.bicycle}</option>
                      <option value="road">{t.planner.road}</option>
                    </select>
                  </div>
                ))}
              </div>
            )}
          </div>

          <div className="card" style={{ maxHeight: 280, overflowY: 'auto' }}>
            <div className="card-title">
              {t.planner.savedRoutes} ({savedRoutes.length})
            </div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              {savedRoutes.map((r) => (
                <div
                  key={r.id}
                  style={{
                    padding: '9px 10px',
                    background: editingId === r.id ? 'var(--accent-dim)' : 'var(--surface-2)',
                    borderRadius: 9,
                    display: 'flex',
                    justifyContent: 'space-between',
                    alignItems: 'center',
                    gap: 8,
                    cursor: 'pointer',
                  }}
                  onClick={() => loadRouteIntoPlanner(r)}
                >
                  <div>
                    <div style={{ fontSize: 13, fontWeight: 600 }}>{r.name}</div>
                    <div className="mono" style={{ fontSize: 11.5, color: 'var(--muted)' }}>
                      {formatDistance(r.distance_m, locale)} · +{r.elevation_gain_m} {t.common.meterUnit}
                    </div>
                  </div>
                  <div style={{ display: 'flex', gap: 4 }} onClick={(e) => e.stopPropagation()}>
                    {r.id && (
                      <>
                        <a
                          className="btn btn-sm"
                          href={`/api/routes/${r.id}/export.gpx`}
                          title={t.planner.exportGpx}
                        >
                          <Download size={12} />
                        </a>
                        <button
                          className="btn btn-sm"
                          onClick={async () => {
                            await api.deletePlannedRoute(r.id!);
                            if (editingId === r.id) setEditingId(undefined);
                            await loadSaved();
                          }}
                        >
                          <Trash2 size={12} />
                        </button>
                      </>
                    )}
                  </div>
                </div>
              ))}
            </div>
          </div>
        </div>
      </div>

      {garminModalOpen && (
        <div
          style={{
            position: 'fixed',
            inset: 0,
            background: 'rgba(6, 10, 15, 0.72)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            padding: 16,
            zIndex: 60,
          }}
          onClick={() => setGarminModalOpen(false)}
        >
          <div
            className="card"
            style={{
              width: '100%',
              maxWidth: 520,
              display: 'flex',
              flexDirection: 'column',
              gap: 14,
              boxShadow: '0 24px 60px rgba(0,0,0,0.65)',
            }}
            onClick={(e) => e.stopPropagation()}
          >
            <div className="card-title" style={{ marginBottom: 0 }}>
              <span style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                <Send size={16} color="#38bdf8" />
                <span>{t.planner.sendGarminTitle}</span>
              </span>
              <button
                type="button"
                className="btn btn-sm"
                style={{ padding: '4px 6px' }}
                onClick={() => setGarminModalOpen(false)}
                aria-label={t.planner.close}
              >
                <X size={14} />
              </button>
            </div>

            {garminModalMsg && (
              <div className={`alert ${garminModalMsg.kind === 'ok' ? 'alert-info' : 'alert-error'}`}>
                {garminModalMsg.text}
              </div>
            )}

            {/* USB Section */}
            <div
              style={{
                padding: 12,
                borderRadius: 10,
                background: 'var(--surface-2)',
                border: '1px solid var(--border)',
                display: 'flex',
                flexDirection: 'column',
                gap: 8,
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
                <span style={{ fontWeight: 600, fontSize: 13, display: 'flex', alignItems: 'center', gap: 6 }}>
                  <Usb size={14} color="#22c55e" />
                  {t.planner.sendGarminUsbTitle}
                </span>
                <button
                  type="button"
                  className="btn btn-sm"
                  disabled={garminScanning}
                  onClick={scanGarminDevices}
                >
                  <RefreshCw size={12} /> {t.planner.sendGarminScanUsb}
                </button>
              </div>

              {garminScanning ? (
                <div style={{ fontSize: 12.5, color: 'var(--muted)' }}>{t.planner.sendGarminScanning}</div>
              ) : garminDevices.length > 0 ? (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                  {garminDevices.map((dev) => (
                    <div
                      key={dev.id}
                      style={{
                        display: 'flex',
                        alignItems: 'center',
                        justifyContent: 'space-between',
                        gap: 8,
                        padding: '7px 10px',
                        borderRadius: 8,
                        background: 'var(--surface)',
                        border: '1px solid var(--border)',
                      }}
                    >
                      <div style={{ minWidth: 0 }}>
                        <div style={{ fontSize: 13, fontWeight: 600 }}>{dev.name}</div>
                        <div className="mono" style={{ fontSize: 11, color: 'var(--muted)', wordBreak: 'break-all' }}>
                          {dev.target_dir}
                        </div>
                      </div>
                      <button
                        type="button"
                        className="btn btn-sm btn-primary"
                        disabled={garminSending}
                        onClick={() => handleSendToGarminUsb(dev.target_dir)}
                      >
                        <Send size={12} /> {t.planner.sendGarminSendDevice}
                      </button>
                    </div>
                  ))}
                </div>
              ) : !garminUsbSupported ? (
                <div style={{ fontSize: 12.5, color: 'var(--muted)' }}>{t.planner.sendGarminDockerNoUsb}</div>
              ) : (
                <div style={{ fontSize: 12.5, color: 'var(--muted)' }}>{t.planner.sendGarminNoUsb}</div>
              )}
            </div>

            {/* Wireless via Garmin Connect / Explore */}
            <div
              style={{
                padding: 12,
                borderRadius: 10,
                background: 'var(--surface-2)',
                border: '1px solid var(--border)',
                display: 'flex',
                flexDirection: 'column',
                gap: 8,
              }}
            >
              <div style={{ fontWeight: 600, fontSize: 13, display: 'flex', alignItems: 'center', gap: 6 }}>
                <ExternalLink size={14} color="#38bdf8" />
                {t.planner.sendGarminWebTitle}
              </div>
              <p style={{ margin: 0, fontSize: 12, color: 'var(--muted)', lineHeight: 1.45 }}>
                {t.planner.sendGarminWebHint}
              </p>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
                <button
                  type="button"
                  className="btn btn-sm btn-primary"
                  onClick={() => handleDownloadAndOpenGarminWeb('connect')}
                >
                  <ExternalLink size={12} /> {t.planner.sendGarminOpenConnect}
                </button>
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => handleDownloadAndOpenGarminWeb('explore')}
                >
                  <ExternalLink size={12} /> {t.planner.sendGarminOpenExplore}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}
    </>
  );
}
