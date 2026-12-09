import { useEffect, useMemo, useRef, useState } from 'react';
import maplibregl from 'maplibre-gl';
import {
  Activity,
  Mountain,
  Pause,
  Play,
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
import { useI18n } from '../i18n';
import type { ActivityDetail, ActivitySummary, TrackPoint } from '../types/garmin';
import { formatDistance, formatPace, formatSpeedKmh } from '../utils/format';
import { buildMapStyle, MAP_LAYERS, type MapLayerKey } from '../utils/mapStyles';

interface RouteViewer3DProps {
  activities: ActivitySummary[];
  selectedActivityId: number | null;
  onSelectActivityId: (id: number) => void;
  privacyMode: boolean;
}

type ColorBy = 'speed' | 'hr' | 'elevation' | 'grade' | 'track';
type PositionMode = 'none' | 'filter' | 'snap_trail' | 'snap_bicycle' | 'snap_road';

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

function buildColoredSegmentsGeoJson(points: TrackPoint[], colorBy: ColorBy, fixedColor: string) {
  if (points.length < 2) return { type: 'FeatureCollection' as const, features: [] };

  const vals = points.map((p) => {
    if (colorBy === 'speed') return p.speed_mps ?? 0;
    if (colorBy === 'hr') return p.hr ?? 120;
    if (colorBy === 'elevation') return p.ele_corrected ?? p.ele_raw ?? 0;
    if (colorBy === 'grade') return p.grade_pct ?? 0;
    return 0;
  });
  const minV = Math.min(...vals);
  const maxV = Math.max(...vals);
  const span = Math.max(maxV - minV, 0.001);

  const features = [];
  for (let i = 0; i < points.length - 1; i++) {
    const p0 = points[i];
    const p1 = points[i + 1];
    const color =
      colorBy === 'track' ? fixedColor : interpolateColor((vals[i] - minV) / span);
    features.push({
      type: 'Feature' as const,
      properties: { color },
      geometry: {
        type: 'LineString' as const,
        coordinates: [
          [p0.lon, p0.lat],
          [p1.lon, p1.lat],
        ],
      },
    });
  }
  return { type: 'FeatureCollection' as const, features };
}

export function RouteViewer3D({
  activities,
  selectedActivityId,
  onSelectActivityId,
  privacyMode,
}: RouteViewer3DProps) {
  const { t, locale } = useI18n();
  const gpsActivities = useMemo(() => activities.filter((a) => a.has_gps), [activities]);
  const activeId = selectedActivityId ?? gpsActivities[0]?.id ?? null;

  const [detail, setDetail] = useState<ActivityDetail | null>(null);
  const [layerKey, setLayerKey] = useState<MapLayerKey>('kartverket_topo');
  const [is3D, setIs3D] = useState(true);
  const [exaggeration, setExaggeration] = useState(1.3);
  const [colorBy, setColorBy] = useState<ColorBy>('speed');
  const [useSnapped, setUseSnapped] = useState(true);
  const [showRawGhost, setShowRawGhost] = useState(true);
  const [hiddenTracks, setHiddenTracks] = useState<Record<number, boolean>>({});

  // Correction controls
  const [correctEle, setCorrectEle] = useState(true);
  const [posMode, setPosMode] = useState<PositionMode>('filter');
  const [corrBusy, setCorrBusy] = useState(false);
  const [corrStatus, setCorrStatus] = useState<string | null>(null);

  // Replay & interactive chart selection
  const [hoverIdx, setHoverIdx] = useState<number>(0);
  const [playing, setPlaying] = useState(false);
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
  const waypointMarkersRef = useRef<maplibregl.Marker[]>([]);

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

  const primaryTrack = detail?.tracks[0];
  const primaryPoints = useMemo(() => {
    if (!primaryTrack) return [];
    return useSnapped && primaryTrack.snapped_points
      ? primaryTrack.snapped_points
      : primaryTrack.points;
  }, [primaryTrack, useSnapped]);

  // Initialize MapLibre instance
  useEffect(() => {
    if (!mapContainerRef.current) return;
    const map = new maplibregl.Map({
      container: mapContainerRef.current,
      style: buildMapStyle(layerKey, is3D),
      center: [10.65, 60.5],
      zoom: 11,
      pitch: is3D ? 62 : 0,
      bearing: is3D ? -15 : 0,
      maxPitch: 85,
    });
    map.addControl(new maplibregl.NavigationControl({ visualizePitch: true }), 'bottom-right');
    mapRef.current = map;

    const el = document.createElement('div');
    el.style.width = '14px';
    el.style.height = '14px';
    el.style.borderRadius = '50%';
    el.style.background = '#fff';
    el.style.border = '3px solid #22c55e';
    el.style.boxShadow = '0 0 12px rgba(34,197,94,0.85)';
    cursorMarkerRef.current = new maplibregl.Marker({ element: el });

    return () => {
      cursorMarkerRef.current?.remove();
      waypointMarkersRef.current.forEach((m) => m.remove());
      map.remove();
      mapRef.current = null;
    };
  }, []);

  // Update map style when basemap / 3D / exaggeration changes
  useEffect(() => {
    const map = mapRef.current;
    if (!map) return;
    map.setStyle(buildMapStyle(layerKey, is3D));
    map.easeTo({ pitch: is3D ? 62 : 0, duration: 400 });
  }, [layerKey, is3D]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !map.isStyleLoaded()) return;
    if (is3D) {
      map.setTerrain({ source: 'terrainDem', exaggeration });
    }
  }, [exaggeration, is3D]);

  // Draw tracks + waypoints whenever detail/style/options update
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !detail) return;

    const renderLayers = () => {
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

      waypointMarkersRef.current.forEach((m) => m.remove());
      waypointMarkersRef.current = [];

      const bounds = new maplibregl.LngLatBounds();
      let hasCoord = false;

      detail.tracks.forEach((trk, idx) => {
        if (hiddenTracks[trk.id]) return;

        // Raw ghost comparison line if snapped is active
        if (showRawGhost && useSnapped && trk.snapped_points && trk.points.length >= 2) {
          const ghostId = `track-ghost-${trk.id}`;
          map.addSource(ghostId, {
            type: 'geojson',
            data: {
              type: 'Feature',
              properties: {},
              geometry: {
                type: 'LineString',
                coordinates: trk.points.map((p) => [p.lon, p.lat]),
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

        const pts = useSnapped && trk.snapped_points ? trk.snapped_points : trk.points;
        if (pts.length < 2) return;

        pts.forEach((p) => {
          bounds.extend([p.lon, p.lat]);
          hasCoord = true;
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
            'line-opacity': 0.94,
          },
        });

        // Waypoints (e.g. Alpha stand/los/slipp)
        trk.waypoints.forEach((wpt) => {
          const el = document.createElement('div');
          el.style.padding = '3px 7px';
          el.style.borderRadius = '999px';
          el.style.background = wpt.symbol === 'dog' ? '#f97316' : '#0ea5e9';
          el.style.color = '#fff';
          el.style.fontSize = '11px';
          el.style.fontWeight = '700';
          el.style.border = '2px solid #0a0f14';
          el.style.whiteSpace = 'nowrap';
          el.textContent = wpt.name;
          const marker = new maplibregl.Marker({ element: el })
            .setLngLat([wpt.lon, wpt.lat])
            .addTo(map);
          waypointMarkersRef.current.push(marker);
        });
      });

      if (hasCoord) {
        map.fitBounds(bounds, { padding: 65, pitch: is3D ? 62 : 0, duration: 600 });
      }
    };

    if (map.isStyleLoaded()) {
      renderLayers();
    } else {
      map.once('style.load', renderLayers);
    }
  }, [detail, colorBy, useSnapped, showRawGhost, hiddenTracks, layerKey, is3D]);

  // Update live marker position on map
  useEffect(() => {
    const map = mapRef.current;
    const marker = cursorMarkerRef.current;
    if (!map || !marker || !primaryPoints.length) return;
    const pt = primaryPoints[Math.min(hoverIdx, primaryPoints.length - 1)];
    if (pt) {
      marker.setLngLat([pt.lon, pt.lat]).addTo(map);
    }
  }, [hoverIdx, primaryPoints]);

  // Replay timer
  useEffect(() => {
    if (!playing || primaryPoints.length < 2) return;
    const id = window.setInterval(() => {
      setHoverIdx((prev) => {
        if (prev >= primaryPoints.length - 1) {
          setPlaying(false);
          return prev;
        }
        return prev + 1;
      });
    }, 90);
    return () => window.clearInterval(id);
  }, [playing, primaryPoints.length]);

  const handleRunCorrection = async () => {
    if (!detail) return;
    setCorrBusy(true);
    setCorrStatus(null);
    try {
      const res = await api.correctActivity(detail.id, {
        correct_elevation: correctEle,
        position_mode: posMode,
      });
      setCorrStatus(res.messages.join(' · '));
      await loadDetail(detail.id);
    } catch (e) {
      setCorrStatus(`Feil: ${(e as Error).message}`);
    } finally {
      setCorrBusy(false);
    }
  };

  const handleComputeSegment = async () => {
    if (!detail) return;
    const res = await api.getSegmentStats(detail.id, {
      track_index: 0,
      start_idx: segStart,
      end_idx: segEnd,
      use_snapped: useSnapped,
    });
    setSegStats(res);
  };

  const chartData = useMemo(
    () =>
      primaryPoints.map((p, idx) => ({
        idx,
        distKm: Number((p.dist_m / 1000).toFixed(2)),
        eleRaw: p.ele_raw,
        eleCorr: p.ele_corrected ?? p.ele_raw,
        speedKmh: p.speed_mps ? Number((p.speed_mps * 3.6).toFixed(1)) : 0,
        hr: p.hr,
      })),
    [primaryPoints],
  );

  const activePoint = primaryPoints[hoverIdx];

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
                {t.mapLayers[k] || k}
              </option>
            ))}
          </select>

          <button className={`btn ${is3D ? 'btn-active' : ''}`} onClick={() => setIs3D((v) => !v)}>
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

            {is3D && (
              <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12 }}>
                <span>
                  {t.route3d.terrainExag} {exaggeration.toFixed(1)}x
                </span>
                <input
                  type="range"
                  min={1}
                  max={2.5}
                  step={0.1}
                  value={exaggeration}
                  onChange={(e) => setExaggeration(Number(e.target.value))}
                  style={{ width: 70 }}
                />
              </label>
            )}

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
      </div>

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
              {formatSpeedKmh(activePoint.speed_mps, locale)} ({formatPace(activePoint.speed_mps)})
            </div>
          </div>
          <div>
            <span style={{ color: 'var(--muted)', fontSize: 12 }}>{t.route3d.elevationGainLoss}</span>
            <div className="mono" style={{ fontWeight: 700 }}>
              {activePoint.ele_corrected ?? activePoint.ele_raw ?? '–'} m{' '}
              <span style={{ color: 'var(--muted)', fontWeight: 400 }}>
                ({t.route3d.rawPrefix}: {activePoint.ele_raw ?? '–'} m)
              </span>
            </div>
          </div>
          <div>
            <span style={{ color: 'var(--muted)', fontSize: 12 }}>{t.route3d.gradeHr}</span>
            <div className="mono" style={{ fontWeight: 700 }}>
              {activePoint.grade_pct ?? 0}% · {activePoint.hr ? `${activePoint.hr} bpm` : '–'}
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
                  setHoverIdx(state.activeTooltipIndex);
                }
              }}
            >
              <CartesianGrid stroke="#233140" strokeDasharray="3 3" />
              <XAxis dataKey="distKm" stroke="#8b9bb0" fontSize={11} unit=" km" />
              <YAxis yAxisId="ele" stroke="#8b9bb0" fontSize={11} unit=" m" domain={['auto', 'auto']} />
              <YAxis yAxisId="spd" orientation="right" stroke="#38bdf8" fontSize={11} unit=" km/h" />
              <Tooltip
                contentStyle={{ background: '#111921', border: '1px solid #233140', borderRadius: 10 }}
              />
              {segEnd > segStart && chartData[segStart] && chartData[segEnd] && (
                <ReferenceArea
                  yAxisId="ele"
                  x1={chartData[segStart].distKm}
                  x2={chartData[segEnd].distKm}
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
              />
              <Line
                yAxisId="ele"
                type="monotone"
                dataKey="eleRaw"
                name={t.route3d.rawEle}
                stroke="#64748b"
                strokeDasharray="3 3"
                dot={false}
              />
              <Line
                yAxisId="spd"
                type="monotone"
                dataKey="speedKmh"
                name={t.route3d.speedKmh}
                stroke="#38bdf8"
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
                {formatDistance(segStats.distance_m, locale)} · +{segStats.elevation_gain_m}m / -{segStats.elevation_loss_m}m ·{' '}
                {t.overview.avg} {formatSpeedKmh(segStats.avg_speed_mps, locale)} · {t.training.max}{' '}
                {formatSpeedKmh(segStats.max_speed_mps, locale)}
                {segStats.avg_hr ? ` · ${segStats.avg_hr} bpm` : ''}
              </div>
            )}
          </div>
        )}
      </div>
    </>
  );
}
