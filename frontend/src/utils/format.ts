import { LOCALES, type LocaleCode } from '../i18n';

export function formatDuration(seconds: number | null | undefined, locale: LocaleCode = 'nb'): string {
  if (!seconds || seconds <= 0) return '0m';
  const total = Math.round(seconds);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const hUnit = locale === 'nb' ? 't' : 'h';
  if (h > 0) return `${h}${hUnit} ${m.toString().padStart(2, '0')}m`;
  if (m > 0) return `${m}m ${s.toString().padStart(2, '0')}s`;
  return `${s}s`;
}

export function formatHours(seconds: number | null | undefined, locale: LocaleCode = 'nb'): string {
  const unit = locale === 'nb' ? 't' : 'h';
  if (!seconds || seconds <= 0) return locale === 'nb' ? `0,0 ${unit}` : `0.0 ${unit}`;
  const num = (seconds / 3600).toFixed(1);
  return `${locale === 'nb' ? num.replace('.', ',') : num} ${unit}`;
}

export function formatDistance(meters: number | null | undefined, locale: LocaleCode = 'nb'): string {
  if (!meters || meters <= 0) return locale === 'nb' ? '0,0 km' : '0.0 km';
  if (meters < 1000) return `${Math.round(meters)} m`;
  const km = (meters / 1000).toFixed(2);
  return `${locale === 'nb' ? km.replace('.', ',') : km} km`;
}

export function formatSpeedKmh(mps: number | null | undefined, locale: LocaleCode = 'nb'): string {
  const unit = locale === 'nb' ? 'km/t' : 'km/h';
  if (!mps || mps <= 0) return locale === 'nb' ? `0,0 ${unit}` : `0.0 ${unit}`;
  const val = (mps * 3.6).toFixed(1);
  return `${locale === 'nb' ? val.replace('.', ',') : val} ${unit}`;
}

export function formatPace(mps: number | null | undefined): string {
  if (!mps || mps <= 0.2) return '–';
  const secPerKm = 1000 / mps;
  const min = Math.floor(secPerKm / 60);
  const sec = Math.round(secPerKm % 60);
  return `${min}:${sec.toString().padStart(2, '0')} /km`;
}

export function formatDateShort(iso: string | null | undefined, locale: LocaleCode = 'nb'): string {
  if (!iso) return '–';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 10);
  return d.toLocaleDateString(locale === 'nb' ? 'nb-NO' : 'en-US', { day: '2-digit', month: 'short' });
}

export function formatDateTime(iso: string | null | undefined, locale: LocaleCode = 'nb'): string {
  if (!iso) return '–';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(locale === 'nb' ? 'nb-NO' : 'en-US', {
    day: '2-digit',
    month: 'short',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

export type DeviceCategory = 'watch' | 'alpha_handheld' | 'other';

export function getDeviceCategory(deviceType: string | null | undefined): DeviceCategory {
  const dt = (deviceType || '').toLowerCase();
  if (dt === 'watch') return 'watch';
  if (dt === 'alpha' || dt === 'handheld') return 'alpha_handheld';
  return 'other';
}

export function translateActivityType(t: string, locale: LocaleCode = 'nb'): string {
  const dict = LOCALES[locale].dict.activityTypes;
  return dict[t] || t.replace(/_/g, ' ');
}

export function haversineMeters(lat1: number, lon1: number, lat2: number, lon2: number): number {
  const R = 6371000;
  const toRad = (deg: number) => (deg * Math.PI) / 180;
  const dLat = toRad(lat2 - lat1);
  const dLon = toRad(lon2 - lon1);
  const a =
    Math.sin(dLat / 2) ** 2 +
    Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLon / 2) ** 2;
  return 2 * R * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
}
