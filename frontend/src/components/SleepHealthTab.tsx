import { useMemo, useState } from 'react';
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

  const hasSelectedInData =
    Boolean(selectedDate) &&
    (sleep.some((s) => s.date === selectedDate) || health.some((h) => h.date === selectedDate));
  const activeDate =
    (hasSelectedInData ? selectedDate : '') ||
    sleep[sleep.length - 1]?.date ||
    health[health.length - 1]?.date ||
    '';
  const activeSleep =
    sleep.find((s) => s.date === activeDate) || (!hasSelectedInData ? sleep[sleep.length - 1] : undefined);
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

  const periodStats = useMemo(() => {
    const hrvVals = health.map((h) => h.hrv_ms).filter((v): v is number => v != null);
    const sleepHrvVals = sleep.map((s) => s.avg_hrv).filter((v): v is number => v != null);
    const hrvPool = hrvVals.length > 0 ? hrvVals : sleepHrvVals;
    const avgHrv =
      hrvPool.length > 0
        ? {
            value: Math.round(hrvPool.reduce((a, b) => a + b, 0) / hrvPool.length),
            count: hrvPool.length,
          }
        : null;

    const rhrVals = health.map((h) => h.resting_hr).filter((v): v is number => v != null);
    const avgRhr =
      rhrVals.length > 0
        ? {
            value: Math.round(rhrVals.reduce((a, b) => a + b, 0) / rhrVals.length),
            count: rhrVals.length,
          }
        : null;

    const tempByDate = new Map<string, number>();
    for (const s of sleep) {
      if (s.temp_deviation_c != null) tempByDate.set(s.date, s.temp_deviation_c);
    }
    for (const h of health) {
      if (h.temp_deviation_c != null) tempByDate.set(h.date, h.temp_deviation_c);
    }
    const tempVals = Array.from(tempByDate.values());
    const avgTemp =
      tempVals.length > 0
        ? {
            value: Number((tempVals.reduce((a, b) => a + b, 0) / tempVals.length).toFixed(1)),
            count: tempVals.length,
          }
        : null;

    const bpRows = health.filter(
      (h): h is DailyHealth & { bp_systolic: number; bp_diastolic: number } =>
        h.bp_systolic != null && h.bp_diastolic != null,
    );
    const bpAvg =
      bpRows.length > 0
        ? {
            sys: Math.round(bpRows.reduce((a, b) => a + b.bp_systolic, 0) / bpRows.length),
            dia: Math.round(bpRows.reduce((a, b) => a + b.bp_diastolic, 0) / bpRows.length),
            count: bpRows.length,
          }
        : null;

    return { avgHrv, avgRhr, avgTemp, bpAvg };
  }, [health, sleep]);

  const sortedHealthDesc = useMemo(
    () => [...health].sort((a, b) => b.date.localeCompare(a.date)),
    [health],
  );

  const pickLatestNumber = (
    field: 'weight_kg' | 'body_fat_pct' | 'muscle_mass_kg' | 'bmi' | 'vo2_max' | 'fitness_age',
  ): { value: number; date: string; isFallback: boolean } | null => {
    const direct = activeHealth?.[field];
    if (direct != null) {
      return { value: direct, date: activeDate, isFallback: false };
    }
    const candidate =
      sortedHealthDesc.find((h) => (!activeDate || h.date <= activeDate) && h[field] != null) ||
      sortedHealthDesc.find((h) => h[field] != null);
    if (!candidate || candidate[field] == null) return null;
    return { value: candidate[field] as number, date: candidate.date, isFallback: true };
  };

  const formatTempSigned = (val: number) => `${val >= 0 ? '+' : ''}${val.toFixed(1)} ${t.common.celsiusUnit}`;

  const vitalTiles = (() => {
    const tiles: { key: string; label: string; value: string; sub?: string }[] = [];

    if (displayedHrv != null) {
      tiles.push({
        key: 'hrv',
        label: t.sleep.hrv,
        value: `${displayedHrv} ${t.common.msUnit}`,
        sub:
          periodStats.avgHrv != null
            ? fmt(t.sleep.periodAvg, { val: `${periodStats.avgHrv.value} ${t.common.msUnit}` })
            : undefined,
      });
    } else if (periodStats.avgHrv != null) {
      tiles.push({
        key: 'hrv',
        label: t.sleep.hrv,
        value: `${periodStats.avgHrv.value} ${t.common.msUnit}`,
        sub: fmt(t.sleep.avgCountSub, { count: periodStats.avgHrv.count }),
      });
    }

    if (activeHealth?.resting_hr != null) {
      tiles.push({
        key: 'rhr',
        label: t.sleep.rhr,
        value: `${activeHealth.resting_hr} ${t.common.bpmUnit}`,
        sub:
          periodStats.avgRhr != null
            ? fmt(t.sleep.periodAvg, { val: `${periodStats.avgRhr.value} ${t.common.bpmUnit}` })
            : undefined,
      });
    } else if (periodStats.avgRhr != null) {
      tiles.push({
        key: 'rhr',
        label: t.sleep.rhr,
        value: `${periodStats.avgRhr.value} ${t.common.bpmUnit}`,
        sub: fmt(t.sleep.avgCountSub, { count: periodStats.avgRhr.count }),
      });
    }

    const activeTemp = activeHealth?.temp_deviation_c ?? activeSleep?.temp_deviation_c ?? null;
    if (activeTemp != null) {
      tiles.push({
        key: 'temp',
        label: t.sleep.tempDeviation,
        value: formatTempSigned(activeTemp),
        sub:
          periodStats.avgTemp && periodStats.avgTemp.count >= 2
            ? fmt(t.sleep.periodAvg, { val: formatTempSigned(periodStats.avgTemp.value) })
            : undefined,
      });
    } else if (periodStats.avgTemp != null) {
      tiles.push({
        key: 'temp',
        label: t.sleep.tempDeviation,
        value: formatTempSigned(periodStats.avgTemp.value),
        sub: fmt(t.sleep.avgCountSub, { count: periodStats.avgTemp.count }),
      });
    }

    if (activeHealth?.bp_systolic != null && activeHealth?.bp_diastolic != null) {
      tiles.push({
        key: 'bp',
        label: t.sleep.bloodPressure,
        value: `${activeHealth.bp_systolic}/${activeHealth.bp_diastolic} ${t.common.mmhgUnit}`,
        sub:
          periodStats.bpAvg && periodStats.bpAvg.count >= 2
            ? fmt(t.sleep.periodAvg, { val: `${periodStats.bpAvg.sys}/${periodStats.bpAvg.dia}` })
            : undefined,
      });
    } else if (periodStats.bpAvg != null) {
      tiles.push({
        key: 'bp',
        label: t.sleep.bloodPressure,
        value: `${periodStats.bpAvg.sys}/${periodStats.bpAvg.dia} ${t.common.mmhgUnit}`,
        sub: fmt(t.sleep.avgCountSub, { count: periodStats.bpAvg.count }),
      });
    }

    const activeReadiness = activeHealth?.readiness_score ?? activeSleep?.readiness_score ?? null;
    if (activeReadiness != null) {
      tiles.push({ key: 'readiness', label: t.sleep.readiness, value: String(activeReadiness) });
    }
    if (activeHealth?.resilience_level) {
      tiles.push({ key: 'resilience', label: t.sleep.resilience, value: activeHealth.resilience_level });
    }
    if (activeHealth?.vascular_age != null) {
      tiles.push({
        key: 'vascular_age',
        label: t.sleep.vascularAge,
        value: fmt(t.common.yearsShort, { val: activeHealth.vascular_age }),
      });
    }

    const activeResp = activeHealth?.respiration_avg ?? activeSleep?.avg_respiration ?? null;
    if (activeResp != null) {
      tiles.push({
        key: 'respiration',
        label: t.sleep.respiration,
        value: `${activeResp} ${t.common.brpmUnit}`,
      });
    }

    if (activeHealth?.spo2_avg != null) {
      tiles.push({
        key: 'spo2',
        label: t.sleep.dailySpo2,
        value: fmt(t.common.percentValue, { val: activeHealth.spo2_avg }),
      });
    }

    const vo2 = pickLatestNumber('vo2_max');
    if (vo2) {
      tiles.push({
        key: 'vo2_max',
        label: t.sleep.vo2Max,
        value: String(vo2.value),
        sub: vo2.isFallback ? fmt(t.sleep.latestSub, { date: formatDateShort(vo2.date, locale) }) : undefined,
      });
    }

    const fitAge = pickLatestNumber('fitness_age');
    if (fitAge) {
      tiles.push({
        key: 'fitness_age',
        label: t.sleep.fitnessAge,
        value: fmt(t.common.yearsShort, { val: fitAge.value }),
        sub: fitAge.isFallback ? fmt(t.sleep.latestSub, { date: formatDateShort(fitAge.date, locale) }) : undefined,
      });
    }

    const weight = pickLatestNumber('weight_kg');
    if (weight) {
      tiles.push({
        key: 'weight',
        label: t.sleep.weight,
        value: `${weight.value} ${t.common.kgUnit}`,
        sub: weight.isFallback ? fmt(t.sleep.latestSub, { date: formatDateShort(weight.date, locale) }) : undefined,
      });
    }

    const bodyFat = pickLatestNumber('body_fat_pct');
    if (bodyFat) {
      tiles.push({
        key: 'body_fat',
        label: t.sleep.bodyFat,
        value: fmt(t.common.percentValue, { val: bodyFat.value }),
        sub: bodyFat.isFallback
          ? fmt(t.sleep.latestSub, { date: formatDateShort(bodyFat.date, locale) })
          : undefined,
      });
    }

    const muscle = pickLatestNumber('muscle_mass_kg');
    if (muscle) {
      tiles.push({
        key: 'muscle',
        label: t.sleep.muscleMass,
        value: `${muscle.value} ${t.common.kgUnit}`,
        sub: muscle.isFallback ? fmt(t.sleep.latestSub, { date: formatDateShort(muscle.date, locale) }) : undefined,
      });
    }

    const bmi = pickLatestNumber('bmi');
    if (bmi) {
      tiles.push({
        key: 'bmi',
        label: t.sleep.bmi,
        value: String(bmi.value),
        sub: bmi.isFallback ? fmt(t.sleep.latestSub, { date: formatDateShort(bmi.date, locale) }) : undefined,
      });
    }

    return tiles;
  })();

  const hasBodyFitness = vitalTiles.length > 0 || activeTags.length > 0;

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
          {hasBodyFitness && (
            <>
              <div className="card-title">{t.sleep.bodyAndFitness}</div>
              {vitalTiles.length > 0 && (
                <div
                  style={{
                    display: 'grid',
                    gridTemplateColumns: 'repeat(auto-fill, minmax(145px, 1fr))',
                    gap: '12px 18px',
                    fontSize: 13,
                  }}
                >
                  {vitalTiles.map((tile) => (
                    <div key={tile.key}>
                      <span style={{ color: 'var(--muted)', fontSize: 11.5 }}>{tile.label}</span>
                      <div className="mono" style={{ fontWeight: 700, fontSize: 14 }}>
                        {tile.value}
                      </div>
                      {tile.sub && (
                        <div style={{ color: 'var(--muted)', fontSize: 11 }}>{tile.sub}</div>
                      )}
                    </div>
                  ))}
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
