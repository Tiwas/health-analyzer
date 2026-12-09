import { useMemo, useState } from 'react';
import { Compass, Dog, GitMerge, Search, Trash2, Upload, Watch } from 'lucide-react';
import { api } from '../api/client';
import { useI18n } from '../i18n';
import type { ActivityDetail, ActivitySummary } from '../types/garmin';
import {
  formatDateTime,
  formatDistance,
  formatDuration,
  formatPace,
  formatSpeedKmh,
  translateActivityType,
} from '../utils/format';

interface TrainingTabProps {
  activities: ActivitySummary[];
  includeDuplicates: boolean;
  onToggleDuplicates: (val: boolean) => void;
  onRefresh: () => Promise<void>;
  onOpen3D: (id: number) => void;
}

export function TrainingTab({
  activities,
  includeDuplicates,
  onToggleDuplicates,
  onRefresh,
  onOpen3D,
}: TrainingTabProps) {
  const { t, locale, fmt } = useI18n();
  const [deviceFilter, setDeviceFilter] = useState<'all' | 'watch' | 'alpha'>('all');
  const [search, setSearch] = useState('');
  const [selectedDetail, setSelectedDetail] = useState<ActivityDetail | null>(null);
  const [uploadMsg, setUploadMsg] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const filtered = useMemo(() => {
    return activities.filter((a) => {
      if (deviceFilter !== 'all' && a.device_type !== deviceFilter) return false;
      if (search.trim()) {
        const q = search.toLowerCase();
        return a.name.toLowerCase().includes(q) || a.device_name.toLowerCase().includes(q);
      }
      return true;
    });
  }, [activities, deviceFilter, search]);

  const handleSelect = async (id: number) => {
    const detail = await api.getActivity(id);
    setSelectedDetail(detail);
  };

  const handleUpload = async (files: FileList | null) => {
    if (!files || !files.length) return;
    setBusy(true);
    setUploadMsg(null);
    try {
      const res = await api.uploadActivity(files[0]);
      setUploadMsg(
        fmt(t.training.importSuccess, {
          name: res.name,
          tracks: res.tracks_count,
          type: res.device_type,
        }),
      );
      await onRefresh();
      await handleSelect(res.id);
    } catch (e) {
      setUploadMsg(fmt(t.training.importError, { error: (e as Error).message }));
    } finally {
      setBusy(false);
    }
  };

  const handleDelete = async (id: number) => {
    await api.deleteActivity(id);
    if (selectedDetail?.id === id) setSelectedDetail(null);
    await onRefresh();
  };

  const handlePromote = async (id: number) => {
    await api.promoteActivity(id);
    await onRefresh();
  };

  const handleMerge = async (secondary: ActivitySummary) => {
    const primary = activities.find(
      (a) =>
        a.id !== secondary.id &&
        a.overlap_group_id === secondary.overlap_group_id &&
        !a.is_duplicate_hidden,
    );
    if (!primary) return;
    await api.mergeActivities(primary.id, secondary.id);
    await onRefresh();
  };

  return (
    <>
      <div className="page-header">
        <div>
          <h2 className="page-title">{t.training.title}</h2>
          <p className="page-subtitle">{t.training.subtitle}</p>
        </div>
        <label className="btn btn-primary" style={{ cursor: 'pointer' }}>
          <Upload size={15} />
          <span>{busy ? t.training.importing : t.training.importBtn}</span>
          <input
            type="file"
            accept=".gpx,.fit,.tcx,.kml,.zip"
            style={{ display: 'none' }}
            onChange={(e) => handleUpload(e.target.files)}
          />
        </label>
      </div>

      {uploadMsg && <div className="alert alert-info">{uploadMsg}</div>}

      <div className="card" style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center' }}>
        <div style={{ display: 'flex', gap: 6 }}>
          <button
            className={`btn btn-sm ${deviceFilter === 'all' ? 'btn-active' : ''}`}
            onClick={() => setDeviceFilter('all')}
          >
            {t.training.all} ({activities.length})
          </button>
          <button
            className={`btn btn-sm ${deviceFilter === 'watch' ? 'btn-active' : ''}`}
            onClick={() => setDeviceFilter('watch')}
          >
            <Watch size={14} /> {t.training.watch}
          </button>
          <button
            className={`btn btn-sm ${deviceFilter === 'alpha' ? 'btn-active' : ''}`}
            onClick={() => setDeviceFilter('alpha')}
          >
            <Dog size={14} /> {t.training.alpha}
          </button>
        </div>

        <div style={{ marginLeft: 'auto', display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 12 }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12.5, color: 'var(--muted)' }}>
            <input
              type="checkbox"
              checked={includeDuplicates}
              onChange={(e) => onToggleDuplicates(e.target.checked)}
            />
            {t.training.showDuplicates}
          </label>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <Search size={15} color="#8b9bb0" />
            <input
              className="input"
              placeholder={t.training.searchPlaceholder}
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
          </div>
        </div>
      </div>

      <div className="grid-2" style={{ gridTemplateColumns: selectedDetail ? '1.25fr 1fr' : '1fr' }}>
        <div className="card">
          <div className="card-title">
            <span>
              {t.training.activityLog} ({filtered.length})
            </span>
          </div>
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>{t.training.nameDate}</th>
                  <th>{t.overview.cols.device}</th>
                  <th>{t.overview.cols.distance}</th>
                  <th>{t.overview.cols.duration}</th>
                  <th>{t.overview.cols.gain}</th>
                  <th>{t.training.paceSpeed}</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                {filtered.map((act) => (
                  <tr
                    key={act.id}
                    className="clickable-row"
                    onClick={() => handleSelect(act.id)}
                    style={
                      selectedDetail?.id === act.id
                        ? { background: 'rgba(34, 197, 94, 0.1)' }
                        : undefined
                    }
                  >
                    <td>
                      <div style={{ fontWeight: 600, display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                        <span>{act.name}</span>
                        {act.overlap_group_id && (
                          <span className="badge" style={{ fontSize: 10 }}>
                            {act.is_duplicate_hidden ? t.training.hiddenDupBadge : t.training.overlapBadge}
                          </span>
                        )}
                      </div>
                      <div style={{ fontSize: 11.5, color: 'var(--muted)' }}>
                        {formatDateTime(act.start_time, locale)} · {translateActivityType(act.activity_type, locale)} · {act.source}
                      </div>
                    </td>
                    <td>
                      <span className={`badge ${act.device_type === 'alpha' ? 'badge-alpha' : 'badge-watch'}`}>
                        {act.device_name || act.device_type}
                      </span>
                    </td>
                    <td className="mono">{formatDistance(act.distance_m, locale)}</td>
                    <td className="mono">{formatDuration(act.duration_sec, locale)}</td>
                    <td className="mono">
                      +{Math.round(act.corrected_gain_m ?? act.elevation_gain_m)} m
                    </td>
                    <td className="mono">
                      {formatSpeedKmh(act.avg_speed_mps, locale)}
                      <div style={{ fontSize: 11, color: 'var(--muted)' }}>{formatPace(act.avg_speed_mps)}</div>
                    </td>
                    <td onClick={(e) => e.stopPropagation()} style={{ whiteSpace: 'nowrap' }}>
                      {act.is_duplicate_hidden && (
                        <>
                          <button
                            className="btn btn-sm"
                            onClick={() => handlePromote(act.id)}
                            title={t.training.useInstead}
                          >
                            {t.training.useInstead}
                          </button>{' '}
                          {act.has_gps && (
                            <button
                              className="btn btn-sm"
                              onClick={() => handleMerge(act)}
                              title={t.training.mergeWith}
                            >
                              <GitMerge size={13} />
                            </button>
                          )}{' '}
                        </>
                      )}
                      {act.has_gps && (
                        <button
                          className="btn btn-sm btn-primary"
                          onClick={() => onOpen3D(act.id)}
                          title={t.training.openIn3D}
                        >
                          <Compass size={13} /> 3D
                        </button>
                      )}{' '}
                      <button
                        className="btn btn-sm"
                        onClick={() => handleDelete(act.id)}
                        title={t.training.deleteActivity}
                      >
                        <Trash2 size={13} />
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>

        {selectedDetail && (
          <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: 8 }}>
              <div>
                <h3 style={{ margin: 0, fontSize: 17 }}>{selectedDetail.name}</h3>
                <p style={{ margin: '4px 0 0', fontSize: 12, color: 'var(--muted)' }}>
                  {selectedDetail.device_name} · {formatDateTime(selectedDetail.start_time, locale)}
                </p>
              </div>
              {selectedDetail.has_gps && (
                <button className="btn btn-primary btn-sm" onClick={() => onOpen3D(selectedDetail.id)}>
                  <Compass size={14} /> {t.training.open3DRute}
                </button>
              )}
            </div>

            <div className="kpi-grid" style={{ gridTemplateColumns: 'repeat(2, 1fr)' }}>
              <div className="kpi-card" style={{ padding: 11 }}>
                <div className="kpi-label">{t.training.distanceTime}</div>
                <div className="kpi-value" style={{ fontSize: 18 }}>
                  {formatDistance(selectedDetail.distance_m, locale)}
                </div>
                <div className="kpi-sub">{formatDuration(selectedDetail.duration_sec, locale)}</div>
              </div>
              <div className="kpi-card" style={{ padding: 11 }}>
                <div className="kpi-label">{t.training.elevationRawVsCorr}</div>
                <div className="kpi-value" style={{ fontSize: 18 }}>
                  +{Math.round(selectedDetail.corrected_gain_m ?? selectedDetail.elevation_gain_m)} m
                </div>
                <div className="kpi-sub">
                  {t.training.rawGps}: +{Math.round(selectedDetail.elevation_gain_m)} m
                </div>
              </div>
              <div className="kpi-card" style={{ padding: 11 }}>
                <div className="kpi-label">{t.training.hrAvgMax}</div>
                <div className="kpi-value" style={{ fontSize: 18 }}>
                  {selectedDetail.avg_hr ? `${selectedDetail.avg_hr} bpm` : '–'}
                </div>
                <div className="kpi-sub">
                  {t.training.max}: {selectedDetail.max_hr ?? '–'} bpm
                </div>
              </div>
              <div className="kpi-card" style={{ padding: 11 }}>
                <div className="kpi-label">{t.training.teCalories}</div>
                <div className="kpi-value" style={{ fontSize: 18 }}>
                  {selectedDetail.training_effect_aerobic ?? '–'} AE
                </div>
                <div className="kpi-sub">
                  {selectedDetail.calories ? `${selectedDetail.calories} kcal` : '–'}
                </div>
              </div>
            </div>

            <div>
              <div className="card-title">
                {t.training.includedTracks} ({selectedDetail.tracks.length})
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                {selectedDetail.tracks.map((trk) => (
                  <div
                    key={trk.id}
                    style={{
                      display: 'flex',
                      justifyContent: 'space-between',
                      alignItems: 'center',
                      padding: '9px 11px',
                      background: 'var(--surface-2)',
                      borderRadius: 9,
                      borderLeft: `4px solid ${trk.color}`,
                    }}
                  >
                    <div>
                      <div style={{ fontWeight: 600, fontSize: 13 }}>{trk.track_name}</div>
                      <div style={{ fontSize: 11.5, color: 'var(--muted)' }}>
                        {t.training.role}: {trk.track_role} · {trk.points.length} {t.training.points} ·{' '}
                        {trk.waypoints.length} {t.training.waypoints}
                      </div>
                    </div>
                    <div className="mono" style={{ fontSize: 12.5, textAlign: 'right' }}>
                      <div>{formatDistance(trk.stats.distance_m, locale)}</div>
                      <div style={{ color: 'var(--muted)' }}>{formatSpeedKmh(trk.stats.avg_speed_mps, locale)}</div>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          </div>
        )}
      </div>
    </>
  );
}
