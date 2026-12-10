import { useState } from 'react';
import {
  Bar,
  BarChart,
  CartesianGrid,
  ComposedChart,
  Line,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { LOCALES, useI18n } from '../i18n';
import type { CorrelationRow, DailyHealth, SleepRecord } from '../types/garmin';
import { formatDateShort, formatHours } from '../utils/format';

interface SleepHealthTabProps {
  sleep: SleepRecord[];
  health: DailyHealth[];
  correlations: CorrelationRow[];
}

export function SleepHealthTab({ sleep, health, correlations }: SleepHealthTabProps) {
  const { t, locale } = useI18n();
  const [selectedDate, setSelectedDate] = useState<string>(sleep[sleep.length - 1]?.date || '');

  const activeSleep = sleep.find((s) => s.date === selectedDate) || sleep[sleep.length - 1];
  const activeHealth =
    health.find((h) => h.date === (activeSleep?.date || selectedDate)) || health[health.length - 1];

  const sleepStagesData = sleep.map((s) => ({
    date: formatDateShort(s.date, locale),
    rawDate: s.date,
    dyp: Number((s.deep_sec / 3600).toFixed(2)),
    lett: Number((s.light_sec / 3600).toFixed(2)),
    rem: Number((s.rem_sec / 3600).toFixed(2)),
    vaken: Number((s.awake_sec / 3600).toFixed(2)),
    score: s.sleep_score,
  }));

  const corrData = correlations.map((c) => ({
    date: formatDateShort(c.date, locale),
    hrv: c.hrv_ms,
    rhr: c.resting_hr,
    stress: c.stress_avg,
    treningKm: Number((c.training_distance_m / 1000).toFixed(1)),
  }));

  return (
    <>
      <div className="page-header">
        <div>
          <h2 className="page-title">{t.sleep.title}</h2>
          <p className="page-subtitle">{t.sleep.subtitle}</p>
        </div>
        <select
          className="select"
          value={activeSleep?.date || ''}
          onChange={(e) => setSelectedDate(e.target.value)}
        >
          {sleep.map((s) => (
            <option key={s.date} value={s.date}>
              {s.date} ({t.overview.score}: {s.sleep_score ?? '–'})
            </option>
          ))}
        </select>
      </div>

      {activeSleep && (
        <div className="kpi-grid">
          <div className="kpi-card">
            <div className="kpi-label">
              {t.sleep.totalSleep} ({activeSleep.date})
            </div>
            <div className="kpi-value">{formatHours(activeSleep.duration_sec, locale)}</div>
            <div className="kpi-sub">
              {t.overview.score}: {activeSleep.sleep_score ?? '–'} ({activeSleep.sleep_quality || '–'})
            </div>
          </div>
          <div className="kpi-card">
            <div className="kpi-label">{t.sleep.deepRemLight}</div>
            <div className="kpi-value" style={{ fontSize: 19 }}>
              {formatHours(activeSleep.deep_sec, locale)} / {formatHours(activeSleep.rem_sec, locale)}
            </div>
            <div className="kpi-sub">
              {t.sleep.light}: {formatHours(activeSleep.light_sec, locale)} · {t.sleep.awake}:{' '}
              {Math.round(activeSleep.awake_sec / 60)} {t.common.minUnit}
            </div>
          </div>
          <div className="kpi-card">
            <div className="kpi-label">{t.sleep.overnightHrvHr}</div>
            <div className="kpi-value">
              {activeSleep.avg_hrv ?? activeHealth?.hrv_ms ?? '–'} {t.common.msUnit}
            </div>
            <div className="kpi-sub">
              {t.sleep.avgHr}: {activeSleep.avg_hr ?? '–'} {t.common.bpmUnit} · {t.common.spo2Label}:{' '}
              {activeSleep.avg_spo2 ?? '–'}%
            </div>
          </div>
          <div className="kpi-card">
            <div className="kpi-label">{t.sleep.dailyHealth}</div>
            <div className="kpi-value">
              {activeHealth?.body_battery_high ?? '–'} / {activeHealth?.body_battery_low ?? '–'}
            </div>
            <div className="kpi-sub">
              {t.sleep.steps}: {activeHealth?.steps?.toLocaleString(LOCALES[locale].intlLocale) ?? '–'} ·{' '}
              {t.sleep.stress}: {activeHealth?.stress_avg ?? '–'}
            </div>
          </div>
        </div>
      )}

      <div className="grid-2">
        <div className="card">
          <div className="card-title">{t.sleep.sleepStagesChart}</div>
          <div style={{ width: '100%', height: 270 }}>
            <ResponsiveContainer>
              <BarChart data={sleepStagesData}>
                <CartesianGrid stroke="#233140" strokeDasharray="3 3" />
                <XAxis dataKey="date" stroke="#8b9bb0" fontSize={11} />
                <YAxis stroke="#8b9bb0" fontSize={11} />
                <Tooltip
                  contentStyle={{ background: '#111921', border: '1px solid #233140', borderRadius: 10 }}
                />
                <Bar dataKey="dyp" stackId="a" name={t.sleep.deepSleep} fill="#3b82f6" />
                <Bar dataKey="rem" stackId="a" name={t.sleep.remSleep} fill="#a855f7" />
                <Bar dataKey="lett" stackId="a" name={t.sleep.lightSleep} fill="#38bdf8" />
                <Bar dataKey="vaken" stackId="a" name={t.sleep.awakeTime} fill="#f97316" />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </div>

        <div className="card">
          <div className="card-title">{t.sleep.trainingVsHrvChart}</div>
          <div style={{ width: '100%', height: 270 }}>
            <ResponsiveContainer>
              <ComposedChart data={corrData}>
                <CartesianGrid stroke="#233140" strokeDasharray="3 3" />
                <XAxis dataKey="date" stroke="#8b9bb0" fontSize={11} />
                <YAxis yAxisId="left" stroke="#8b9bb0" fontSize={11} />
                <YAxis yAxisId="right" orientation="right" stroke="#8b9bb0" fontSize={11} />
                <Tooltip
                  contentStyle={{ background: '#111921', border: '1px solid #233140', borderRadius: 10 }}
                />
                <Bar yAxisId="right" dataKey="treningKm" name={t.sleep.trainingKm} fill="rgba(34,197,94,0.35)" />
                <Line yAxisId="left" type="monotone" dataKey="hrv" name={t.common.hrvMsLabel} stroke="#38bdf8" strokeWidth={2} />
                <Line yAxisId="left" type="monotone" dataKey="rhr" name={t.overview.restingHr} stroke="#ef4444" strokeWidth={2} />
              </ComposedChart>
            </ResponsiveContainer>
          </div>
        </div>
      </div>

      <div className="card">
        <div className="card-title">{t.sleep.dailyLog}</div>
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>{t.sleep.date}</th>
                <th>{t.sleep.steps}</th>
                <th>{t.overview.restingHr}</th>
                <th>{t.sleep.hrv}</th>
                <th>{t.sleep.readinessCol}</th>
                <th>{t.common.bodyBattery}</th>
                <th>{t.sleep.weightCol}</th>
                <th>{t.sleep.bpCol}</th>
                <th>{t.sleep.sleepCol}</th>
              </tr>
            </thead>
            <tbody>
              {health
                .slice()
                .reverse()
                .slice(0, 14)
                .map((row) => {
                  const sl = sleep.find((x) => x.date === row.date);
                  const tempStr =
                    row.temp_deviation_c != null
                      ? ` (${row.temp_deviation_c >= 0 ? '+' : ''}${row.temp_deviation_c}${t.common.celsiusUnit})`
                      : '';
                  return (
                    <tr
                      key={row.date}
                      className="clickable-row"
                      onClick={() => setSelectedDate(row.date)}
                    >
                      <td className="mono">{row.date}</td>
                      <td className="mono">
                        {row.steps != null ? row.steps.toLocaleString(LOCALES[locale].intlLocale) : '–'}
                      </td>
                      <td className="mono">
                        {row.resting_hr != null ? `${row.resting_hr} ${t.common.bpmUnit}` : '–'}
                      </td>
                      <td className="mono">
                        {row.hrv_ms != null ? `${row.hrv_ms} ${t.common.msUnit}` : '–'}
                      </td>
                      <td className="mono">
                        {row.readiness_score ?? '–'}
                        {tempStr}
                      </td>
                      <td className="mono">
                        {row.body_battery_high ?? '–'} / {row.body_battery_low ?? '–'}
                      </td>
                      <td className="mono">
                        {row.weight_kg ? `${row.weight_kg} ${t.common.kgUnit}` : '–'}
                        {row.body_fat_pct != null ? ` (${row.body_fat_pct}%)` : ''}
                      </td>
                      <td className="mono">
                        {row.bp_systolic && row.bp_diastolic ? `${row.bp_systolic}/${row.bp_diastolic}` : '–'}
                      </td>
                      <td className="mono">
                        {sl ? `${formatHours(sl.duration_sec, locale)} (${sl.sleep_score ?? '–'})` : '–'}
                      </td>
                    </tr>
                  );
                })}
            </tbody>
          </table>
        </div>
      </div>
    </>
  );
}
