import type { TranslationDict } from '../i18n/locales/en';

const BROWSER_GEO_STORAGE_KEY = 'health_analyzer_allow_browser_geo';

export function getBrowserGeolocationEnabled(): boolean {
  try {
    return localStorage.getItem(BROWSER_GEO_STORAGE_KEY) === 'true';
  } catch {
    return false;
  }
}

export function setBrowserGeolocationEnabled(enabled: boolean): void {
  try {
    localStorage.setItem(BROWSER_GEO_STORAGE_KEY, enabled ? 'true' : 'false');
  } catch {
    // Ignore storage errors in restricted contexts
  }
}

export function formatGeolocationError(code: string, t: TranslationDict): string {
  switch (code) {
    case 'GEOLOCATION_UNSUPPORTED':
      return t.common.geolocationUnsupported;
    case 'PERMISSION_DENIED':
      return t.common.geolocationPermissionDenied;
    case 'POSITION_UNAVAILABLE':
      return t.common.geolocationUnavailable;
    case 'TIMEOUT':
      return t.common.geolocationTimeout;
    case 'GEOLOCATION_FAILED':
    default:
      return t.common.geolocationFailed;
  }
}

export function getBrowserPosition(timeoutMs = 7000): Promise<{ lat: number; lon: number }> {
  return new Promise((resolve, reject) => {
    if (typeof navigator === 'undefined' || !navigator.geolocation) {
      reject(new Error('GEOLOCATION_UNSUPPORTED'));
      return;
    }
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        resolve({
          lat: pos.coords.latitude,
          lon: pos.coords.longitude,
        });
      },
      (err) => {
        const codeMap: Record<number, string> = {
          1: 'PERMISSION_DENIED',
          2: 'POSITION_UNAVAILABLE',
          3: 'TIMEOUT',
        };
        reject(new Error(codeMap[err.code] || 'GEOLOCATION_FAILED'));
      },
      {
        enableHighAccuracy: false,
        timeout: timeoutMs,
        maximumAge: 300_000,
      },
    );
  });
}
