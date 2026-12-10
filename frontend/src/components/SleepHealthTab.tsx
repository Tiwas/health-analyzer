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
import { hasOwnKey, LOCALES, useI18n } from '../i18n';
import type { CorrelationRow, DailyHealth, SleepRecord } from '../types/garmin';
import { formatDateShort, formatHours } from '../utils/format';

interface SleepHealthTabProps {
  sleep: SleepRecord[];
  health: DailyHealth[];
  correlations: CorrelationRow[];
}

type SleepStageKey = 'deep' | 'rem' | 'light' | 'awake';

const STAGE_CODE_MAP: Record<string, SleepStageKey> = {
  '0': 'deep',
  '0.0': 'deep',
  deep: 'deep',
  '1': 'light',
  '1.0': 'light',
  light: 'light',
  '2': 'rem',
  '2.0': 'rem',
  rem: 'rem',
  '3': 'awake',
  '3.0': 'awake',
  awake: 'awake',
};

function resolveStageKey(raw: string): SleepStageKey | null {
  const key = raw.trim().toLowerCase();
  if (!key) return null;
  if (hasOwnKey(STAGE_CODE_MAP, key)) return STAGE_CODE_MAP[key];
  if (key.includes('deep')) return 'deep';
  if (key.includes('light')) return 'light';
  if (key.includes('rem')) return 'rem';
  if (key.includes('awake')) return 'awake';
  return null;
}

export function SleepHealthTab({ sleep, health, correlations }: SleepHealthTabProps) {
  const { t, locale, fmt } = useI18n();
  const [selectedDate, setSelectedDate] = useState<string>(sleep[sleep.length - 1]?.date || '');

  const activeSleep = sleep.find((s) => s.date === selectedDate) || sleep[sleep.length - 1];
  const activeDate = activeSleep?.date || selectedDate;
  const activeHealth = health.find((h) => h.date === activeDate);
  const displayedHrv = activeSleep?.avg_hrv ?? activeHealth?.hrv_ms ?? null;
  const hrvSourceLabel =
    activeSleep?.avg_hrv != null
      ? t.sleep.hrvSourceSleep
      : activeHealth?.hrv_ms != null
        ? t.sleep.hrvSourceDaily
        : null;

  const activeTags = Array.from(
    new Set([...(activeHealth?.tags || []), ...(activeSleep?.tags || [])].filter(Boolean)),
  );
  const hasBodyFitness =
    activeHealth != null &&
    (activeHealth.muscle_mass_kg != null ||
      activeHealth.bmi != null ||
      activeHealth.vo2_max != null ||
      activeHealth.fitness_age != null ||
      activeHealth.spo2_avg != null ||
      activeTags.length > 0);

  // Normalize Garmin / Oura sleep stage span objects into displayable timeline segments
  const normalizedStages = (() => {
    const raw = activeSleep?.stages;
    if (!Array.isArray(raw) || raw.length === 0) return [];
    const out: { level: SleepStageKey; weight: number }[] = [];
    for (const item of raw) {
      if (!item || typeof item !== 'object') continue;
      const rec = item as Record<string, unknown>;
      const rawLv = String(rec.activityLevel ?? rec.stage ?? rec.level ?? rec.type ?? '');
      const level = resolveStageKey(rawLv);
      if (!level) continue;
      let weight = Number(rec.duration_sec ?? rec.duration ?? 0);
      if (!Number.isFinite(weight) || weight <= 0) {
        weight = 0;
        if (rec.startGMT && rec.endGMT) {
          const t0 = Date.parse(String(rec.startGMT));
          const t1 = Date.parse(String(rec.endGMT));
          if (Number.isFinite(t0) && Number.isFinite(t1) && t1 > t0) {
            weight = (t1 - t0) / 1000;
          }
        }
      }
      if (!(weight > 0)) continue;
      out.push({ level, weight });
    }
    return out;
  })();
  const stageTotalWeight = normalizedStages.reduce((acc, s) => acc + s.weight, 0);
  const stageColors: Record<SleepStageKey, string> = {
    deep: '#3b82f6',
    rem: '#a855f7',
    light: '#38bdf8',
    awake: '#f97316',
  };
  const stageLabels: Record<SleepStageKey, string> = {
    deep: t.sleep.deepSleep,
    rem: t.sleep.remSleep,
    light: t.sleep.lightSleep,
    awake: t.sleep.awakeTime,
  };

  const sleepStagesData = sleep.map((s) => ({
    date: formatDateShort(s.date, locale),
    rawDate: s.date,
    deep: Number((s.deep_sec / 3600).toFixed(2)),
    light: Number((s.light_sec / 3600).toFixed(2)),
    rem: Number((s.rem_sec / 3600).toFixed(2)),
    awake: Number((s.awake_sec / 3600).toFixed(2)),
    score: s.sleep_score,
  }));

  const corrData = correlations.map((c) => ({
    date: formatDateShort(c.date, locale),
    hrv: c.hrv_ms,
    rhr: c.resting_hr,
    stress: c.stress_avg,
    trainingKm: Number((c.training_distance_m / 1000).toFixed(1)),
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
            <div className="kpi-label">
              {t.sleep.overnightHrvHr}
              {hrvSourceLabel ? ` (${hrvSourceLabel})` : ''}
            </div>
            <div className="kpi-value">
              {displayedHrv != null ? `${displayedHrv} ${t.common.msUnit}` : '–'}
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

      {(hasBodyFitness || (normalizedStages.length > 0 && stageTotalWeight > 0)) && (
        <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          {hasBodyFitness && activeHealth && (
            <>
              <div className="card-title">{t.sleep.bodyAndFitness}</div>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 18, alignItems: 'center', fontSize: 13 }}>
                {activeHealth.muscle_mass_kg != null && (
                  <div>
                    <span style={{ color: 'var(--muted)', fontSize: 11.5 }}>{t.sleep.muscleMass}</span>
                    <div className="mono" style={{ fontWeight: 700 }}>
                      {activeHealth.muscle_mass_kg} {t.common.kgUnit}
                    </div>
                  </div>
                )}
                {activeHealth.bmi != null && (
                  <div>
                    <span style={{ color: 'var(--muted)', fontSize: 11.5 }}>{t.sleep.bmi}</span>
                    <div className="mono" style={{ fontWeight: 700 }}>
                      {activeHealth.bmi}
                    </div>
                  </div>
                )}
                {activeHealth.vo2_max != null && (
                  <div>
                    <span style={{ color: 'var(--muted)', fontSize: 11.5 }}>{t.sleep.vo2Max}</span>
                    <div className="mono" style={{ fontWeight: 700 }}>
                      {activeHealth.vo2_max}
                    </div>
                  </div>
                )}
                {activeHealth.fitness_age != null && (
                  <div>
                    <span style={{ color: 'var(--muted)', fontSize: 11.5 }}>{t.sleep.fitnessAge}</span>
                    <div className="mono" style={{ fontWeight: 700 }}>
                      {fmt(t.common.yearsShort, { val: activeHealth.fitness_age })}
                    </div>
                  </div>
                )}
                {activeHealth.spo2_avg != null && (
                  <div>
                    <span style={{ color: 'var(--muted)', fontSize: 11.5 }}>{t.sleep.dailySpo2}</span>
                    <div className="mono" style={{ fontWeight: 700 }}>
                      {activeHealth.spo2_avg}%
                    </div>
                  </div>
                )}
                {activeTags.length > 0 && (
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                    <span style={{ color: 'var(--muted)', fontSize: 11.5 }}>{t.sleep.tagsLabel}:</span>
                    {activeTags.map((tag) => (
                      <span
                        key={tag}
                        style={{
                          padding: '2px 8px',
                          borderRadius: 999,
                          fontSize: 11.5,
                          background: 'rgba(56, 189, 248, 0.14)',
                          border: '1px solid rgba(56, 189, 248, 0.35)',
                          color: '#bae6fd',
                        }}
                      >
                        {tag}
                      </span>
                    ))}
                  </div>
                )}
              </div>
            </>
          )}

          {normalizedStages.length > 0 && stageTotalWeight > 0 && (
            <div>
              <div
                style={{
                  display: 'flex',
                  justifyContent: 'space-between',
                  alignItems: 'center',
                  marginBottom: 6,
                  fontSize: 12,
                  color: 'var(--muted)',
                }}
              >
                <span style={{ fontWeight: 600, color: 'var(--text)' }}>{t.sleep.sleepTimelineTitle}</span>
                <span>
                  {t.sleep.deepSleep} · {t.sleep.remSleep} · {t.sleep.lightSleep} · {t.sleep.awakeTime}
                </span>
              </div>
              <div
                style={{
                  display: 'flex',
                  width: '100%',
                  height: 14,
                  borderRadius: 7,
                  overflow: 'hidden',
                  background: 'var(--surface-2)',
                }}
              >
                {normalizedStages.map((seg, i) => (
                  <div
                    key={i}
                    style={{
                      width: `${(seg.weight / stageTotalWeight) * 100}%`,
                      background: stageColors[seg.level],
                    }}
                    title={stageLabels[seg.level]}
                  />
                ))}
              </div>
            </div>
          )}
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
                <Bar dataKey="deep" stackId="a" name={t.sleep.deepSleep} fill="#3b82f6" />
                <Bar dataKey="rem" stackId="a" name={t.sleep.remSleep} fill="#a855f7" />
                <Bar dataKey="light" stackId="a" name={t.sleep.lightSleep} fill="#38bdf8" />
                <Bar dataKey="awake" stackId="a" name={t.sleep.awakeTime} fill="#f97316" />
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
                <Bar yAxisId="right" dataKey="trainingKm" name={t.sleep.trainingKm} fill="rgba(34,197,94,0.35)" />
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
