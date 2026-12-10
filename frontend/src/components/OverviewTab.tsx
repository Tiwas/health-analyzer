import { Activity, BatteryCharging, HeartPulse, Moon, Mountain, Route, Scale, Thermometer } from 'lucide-react';
import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { useI18n } from '../i18n';
import type { OverviewResponse } from '../types/garmin';
import {
  formatDateShort,
  formatDistance,
  formatDuration,
  formatHours,
  formatSpeedKmh,
  getDeviceBadgeClass,
  translateActivityType,
} from '../utils/format';

interface OverviewTabProps {
  data: OverviewResponse | null;
  onOpenActivity3D: (activityId: number) => void;
  onGoToTab: (tab: 'training' | 'sleep' | 'planner') => void;
}

export function OverviewTab({ data, onOpenActivity3D, onGoToTab }: OverviewTabProps) {
  const { t, locale, fmt } = useI18n();

  if (!data) {
    return <div className="card">{t.overview.loading}</div>;
  }

  const h = data.latest_health;
  const s = data.latest_sleep;
  const totals = data.activity_totals;

  const healthChartData = data.health_series.map((d) => ({
    date: formatDateShort(d.date, locale),
    hrv: d.hrv_ms,
    rhr: d.resting_hr,
    bb: d.body_battery_high,
    stress: d.stress_avg,
  }));

  const sleepChartData = data.sleep_series.map((d) => ({
    date: formatDateShort(d.date, locale),
    score: d.sleep_score,
    hours: Number((d.duration_sec / 3600).toFixed(1)),
  }));

  return (
    <>
      <div className="page-header">
        <div>
          <h2 className="page-title">{t.overview.title}</h2>
          <p className="page-subtitle">{t.overview.subtitle}</p>
        </div>
        <div style={{ display: 'flex', gap: 8 }}>
          <button className="btn" onClick={() => onGoToTab('training')}>
            <Activity size={15} /> {t.overview.allWorkouts}
          </button>
          <button className="btn btn-primary" onClick={() => onGoToTab('planner')}>
            <Route size={15} /> {t.overview.planNewRoute}
          </button>
        </div>
      </div>

      <div className="kpi-grid">
        <div className="kpi-card">
          <div className="kpi-label">
            <span>{t.overview.bodyBatteryPeak}</span>
            <BatteryCharging size={15} color="#22c55e" />
          </div>
          <div className="kpi-value">{h?.body_battery_high ?? '–'}</div>
          <div className="kpi-sub">
            {t.overview.low}: {h?.body_battery_low ?? '–'} · {t.overview.avgStress}: {h?.stress_avg ?? '–'}
          </div>
        </div>

        <div className="kpi-card">
          <div className="kpi-label">
            <span>{t.overview.hrvAndRhr}</span>
            <HeartPulse size={15} color="#38bdf8" />
          </div>
          <div className="kpi-value">{h?.hrv_ms ? `${h.hrv_ms} ${t.common.msUnit}` : '–'}</div>
          <div className="kpi-sub">
            {t.overview.restingHr}: {h?.resting_hr ?? '–'} {t.common.bpmUnit} · {t.overview.avg30dHrv}:{' '}
            {data.averages.hrv_ms ?? '–'} {t.common.msUnit}
          </div>
        </div>

        <div className="kpi-card">
          <div className="kpi-label">
            <span>{t.overview.lastNightSleep}</span>
            <Moon size={15} color="#a78bfa" />
          </div>
          <div className="kpi-value">{s ? formatHours(s.duration_sec, locale) : '–'}</div>
          <div className="kpi-sub">
            {t.overview.score}: {s?.sleep_score ?? '–'} · {t.overview.avg}: {data.averages.sleep_score ?? '–'}
          </div>
        </div>

        <div className="kpi-card">
          <div className="kpi-label">
            <span>{t.overview.loggedDistance}</span>
            <Mountain size={15} color="#f97316" />
          </div>
          <div className="kpi-value">{formatDistance(totals.total_distance_m, locale)}</div>
          <div className="kpi-sub">
            {totals.count} {t.overview.sessions} · +{Math.round(totals.total_gain_m)} {t.common.meterUnit}
          </div>
        </div>

        {(h?.readiness_score != null || h?.temp_deviation_c != null) && (
          <div className="kpi-card">
            <div className="kpi-label">
              <span>{t.overview.readinessTemp}</span>
              <Thermometer size={15} color="#38bdf8" />
            </div>
            <div className="kpi-value">
              {h?.readiness_score ?? '–'}
              {h?.temp_deviation_c != null && (
                <span style={{ fontSize: 15, marginLeft: 8, color: 'var(--muted)' }}>
                  {h.temp_deviation_c >= 0 ? `+${h.temp_deviation_c}` : h.temp_deviation_c} {t.common.celsiusUnit}
                </span>
              )}
            </div>
            <div className="kpi-sub">
              {h?.resilience_level || '–'} · {h?.vascular_age ? fmt(t.common.yearsShort, { val: h.vascular_age }) : '–'}
            </div>
          </div>
        )}

        {(h?.weight_kg != null || h?.bp_systolic != null) && (
          <div className="kpi-card">
            <div className="kpi-label">
              <span>{t.overview.bodyWeightBp}</span>
              <Scale size={15} color="#22c55e" />
            </div>
            <div className="kpi-value">{h?.weight_kg ? `${h.weight_kg} ${t.common.kgUnit}` : '–'}</div>
            <div className="kpi-sub">
              {h?.body_fat_pct != null ? `${t.overview.bodyFat}: ${h.body_fat_pct}% · ` : ''}
              {h?.bp_systolic && h?.bp_diastolic ? `${t.overview.bp}: ${h.bp_systolic}/${h.bp_diastolic}` : ''}
            </div>
          </div>
        )}
      </div>

      <div className="grid-2">
        <div className="card">
          <div className="card-title">
            <span>{t.overview.hrvChartTitle}</span>
            <button className="btn btn-sm" onClick={() => onGoToTab('sleep')}>
              {t.overview.drillDown}
            </button>
          </div>
          <div style={{ width: '100%', height: 240 }}>
            <ResponsiveContainer>
              <AreaChart data={healthChartData}>
                <CartesianGrid stroke="#233140" strokeDasharray="3 3" />
                <XAxis dataKey="date" stroke="#8b9bb0" fontSize={11} />
                <YAxis stroke="#8b9bb0" fontSize={11} />
                <Tooltip
                  contentStyle={{ background: '#111921', border: '1px solid #233140', borderRadius: 10 }}
                />
                <Area
                  type="monotone"
                  dataKey="bb"
                  name={t.common.bodyBattery}
                  stroke="#22c55e"
                  fill="rgba(34,197,94,0.18)"
                  strokeWidth={2}
                />
                <Area
                  type="monotone"
                  dataKey="hrv"
                  name={t.common.hrvMsLabel}
                  stroke="#38bdf8"
                  fill="rgba(56,189,248,0.14)"
                  strokeWidth={2}
                />
              </AreaChart>
            </ResponsiveContainer>
          </div>
        </div>

        <div className="card">
          <div className="card-title">
            <span>{t.overview.sleepChartTitle}</span>
            <button className="btn btn-sm" onClick={() => onGoToTab('sleep')}>
              {t.overview.sleepDetails}
            </button>
          </div>
          <div style={{ width: '100%', height: 240 }}>
            <ResponsiveContainer>
              <BarChart data={sleepChartData}>
                <CartesianGrid stroke="#233140" strokeDasharray="3 3" />
                <XAxis dataKey="date" stroke="#8b9bb0" fontSize={11} />
                <YAxis stroke="#8b9bb0" fontSize={11} />
                <Tooltip
                  contentStyle={{ background: '#111921', border: '1px solid #233140', borderRadius: 10 }}
                />
                <Bar dataKey="score" name={t.overview.score} fill="#a78bfa" radius={[4, 4, 0, 0]} />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>
      </div>

      <div className="card">
        <div className="card-title">
          <span>{t.overview.recentActivitiesTitle}</span>
        </div>
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>{t.overview.cols.activity}</th>
                <th>{t.overview.cols.device}</th>
                <th>{t.overview.cols.type}</th>
                <th>{t.overview.cols.distance}</th>
                <th>{t.overview.cols.duration}</th>
                <th>{t.overview.cols.gain}</th>
                <th>{t.overview.cols.avgSpeed}</th>
                <th>{t.overview.cols.avgHr}</th>
              </tr>
            </thead>
            <tbody>
              {data.recent_activities.map((act) => (
                <tr
                  key={act.id}
                  className="clickable-row"
                  onClick={() => onOpenActivity3D(act.id)}
                >
                  <td style={{ fontWeight: 600 }}>{act.name}</td>
                  <td>
                    <span className={`badge ${getDeviceBadgeClass(act.device_type)}`}>
                      {act.device_name || act.device_type}
                    </span>
                  </td>
                  <td>{translateActivityType(act.activity_type, locale)}</td>
                  <td className="mono">{formatDistance(act.distance_m, locale)}</td>
                  <td className="mono">{formatDuration(act.duration_sec, locale)}</td>
                  <td className="mono">
                    {act.corrected_gain_m != null ? (
                      <>+{Math.round(act.corrected_gain_m)} {t.common.meterUnit}</>
                    ) : act.elevation_gain_m != null && act.elevation_gain_m > 0 ? (
                      <>
                        +{Math.round(act.elevation_gain_m)} {t.common.meterUnit}
                        <span style={{ fontSize: 10.5, color: 'var(--muted)', marginLeft: 4 }}>
                          ({t.route3d.rawPrefix})
                        </span>
                      </>
                    ) : (
                      '–'
                    )}
                  </td>
                  <td className="mono">{formatSpeedKmh(act.avg_speed_mps, locale)}</td>
                  <td className="mono">{act.avg_hr ? `${act.avg_hr} ${t.common.bpmUnit}` : '–'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </>
  );
}
