import { formatStructuredMessage, hasOwnKey, LOCALES, type LocaleCode, type StructuredMessage } from '../i18n';
import type {
  ActivityDetail,
  ActivitySummary,
  CorrelationRow,
  DailyHealth,
  OverviewResponse,
  PlannedRoute,
  ProviderStatus,
  SleepRecord,
  SourcePriorities,
  SystemStatus,
} from '../types/garmin';

function resolveActiveLocale(): LocaleCode {
  const lang = typeof document !== 'undefined' ? document.documentElement.lang : 'en';
  return hasOwnKey(LOCALES, lang) ? (lang as LocaleCode) : 'en';
}

function formatApiErrorDetail(detail: unknown, status: number): string {
  if (detail && typeof detail === 'object' && 'code' in detail) {
    return formatStructuredMessage(detail as StructuredMessage, resolveActiveLocale());
  }
  if (typeof detail === 'string' && detail.trim()) return detail;
  return `HTTP ${status}`;
}

async function parseErrorResponse(resp: Response): Promise<Error> {
  const body = await resp.json().catch(() => ({}));
  return new Error(formatApiErrorDetail(body.detail, resp.status));
}

/**
 * Encode a provider name as a single URL path segment. Provider names can come from the address bar
 * (the OAuth return), and an unencoded `../settings/...` would let the request reach another endpoint.
 * Encoding stops `/`, `?` and `#`; `.` and `..` stay dot segments after encoding, so they are refused.
 */
function providerSegment(provider: string): string {
  if (provider === '.' || provider === '..') {
    throw new Error(formatStructuredMessage({ code: 'UNKNOWN_PROVIDER', params: { provider } }, resolveActiveLocale()));
  }
  return encodeURIComponent(provider);
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(url, {
    headers: { 'Content-Type': 'application/json', ...(init?.headers || {}) },
    ...init,
  });
  if (!resp.ok) {
    throw await parseErrorResponse(resp);
  }
  return resp.json() as Promise<T>;
}

export const api = {
  getOverview: (days = 30) => request<OverviewResponse>(`/api/health/overview?days=${days}`),
  getDailyHealth: (days = 30) => request<DailyHealth[]>(`/api/health/daily?days=${days}`),
  getSleep: (days = 30) => request<SleepRecord[]>(`/api/health/sleep?days=${days}`),
  getCorrelations: (days = 30) => request<CorrelationRow[]>(`/api/health/correlations?days=${days}`),

  listActivities: async (params?: {
    device_type?: string;
    search?: string;
    include_duplicates?: boolean;
    limit?: number;
    offset?: number;
  }) => {
    const buildUrl = (limitVal: number, offsetVal: number) => {
      const q = new URLSearchParams();
      if (params?.device_type && params.device_type !== 'all') q.set('device_type', params.device_type);
      if (params?.search) q.set('search', params.search);
      if (params?.include_duplicates) q.set('include_duplicates', 'true');
      q.set('limit', String(limitVal));
      q.set('offset', String(offsetVal));
      return `/api/activities?${q.toString()}`;
    };

    if (params?.limit !== undefined || params?.offset !== undefined) {
      return request<ActivitySummary[]>(buildUrl(params.limit ?? 500, params.offset ?? 0));
    }

    const pageSize = 500;
    const all: ActivitySummary[] = [];
    let offset = 0;
    while (true) {
      const resp = await fetch(buildUrl(pageSize, offset), {
        headers: { 'Content-Type': 'application/json' },
      });
      if (!resp.ok) {
        throw await parseErrorResponse(resp);
      }
      const batch = (await resp.json()) as ActivitySummary[];
      all.push(...batch);
      const totalHeader = Number(resp.headers.get('X-Total-Count') || '0');
      offset += batch.length;
      if (batch.length === 0 || batch.length < pageSize || (totalHeader > 0 && all.length >= totalHeader)) {
        break;
      }
    }
    return all;
  },

  mergeActivities: (primaryId: number, secondaryId: number) =>
    request<{ primary_id: number; secondary_id: number; tracks_copied: number }>(
      `/api/activities/${primaryId}/merge/${secondaryId}`,
      { method: 'POST' },
    ),

  promoteActivity: (id: number) =>
    request<{ promoted: number }>(`/api/activities/${id}/promote`, { method: 'POST' }),

  getActivity: (id: number, applyPrivacy?: boolean | null) =>
    request<ActivityDetail>(
      applyPrivacy === undefined || applyPrivacy === null
        ? `/api/activities/${id}`
        : `/api/activities/${id}?apply_privacy=${applyPrivacy}`,
    ),

  uploadActivity: async (file: File) => {
    const fd = new FormData();
    fd.append('file', file);
    const resp = await fetch('/api/activities/upload', { method: 'POST', body: fd });
    if (!resp.ok) {
      throw await parseErrorResponse(resp);
    }
    return resp.json() as Promise<{
      id: number;
      name: string;
      tracks_count: number;
      device_type: string;
      start_time_estimated?: boolean;
      warnings?: StructuredMessage[];
    }>;
  },

  correctActivity: (
    id: number,
    payload: {
      correct_elevation: boolean;
      position_mode: 'none' | 'filter' | 'snap_trail' | 'snap_bicycle' | 'snap_road';
    },
  ) =>
    request<{
      ok: boolean;
      messages: StructuredMessage[];
      corrected_gain_m: number;
      corrected_loss_m: number;
      is_elevation_corrected?: boolean;
      elevation_provider?: string | null;
      is_snapped?: boolean;
    }>(
      `/api/activities/${id}/correct`,
      { method: 'POST', body: JSON.stringify(payload) },
    ),

  getSegmentStats: (
    id: number,
    payload: { track_index: number; start_idx: number; end_idx: number; use_snapped: boolean; apply_privacy?: boolean | null },
  ) =>
    request<{
      start_idx: number;
      end_idx: number;
      points_count: number;
      distance_m: number;
      elevation_gain_m: number;
      elevation_loss_m: number;
      avg_speed_mps: number;
      max_speed_mps: number;
      avg_hr: number | null;
      max_hr: number | null;
    }>(`/api/activities/${id}/segment-stats`, { method: 'POST', body: JSON.stringify(payload) }),

  deleteActivity: (id: number) => request<{ deleted: boolean }>(`/api/activities/${id}`, { method: 'DELETE' }),

  listPlannedRoutes: () => request<PlannedRoute[]>('/api/routes'),
  getPlannedRouteTrack: (id: number, applyPrivacy?: boolean | null) =>
    request<{ id: number; name: string; coordinates: number[][] }>(
      applyPrivacy === undefined || applyPrivacy === null
        ? `/api/routes/${id}/track`
        : `/api/routes/${id}/track?apply_privacy=${applyPrivacy}`,
    ),
  createPlannedRoute: (route: PlannedRoute) =>
    request<PlannedRoute & { warnings?: StructuredMessage[] }>('/api/routes', {
      method: 'POST',
      body: JSON.stringify(route),
    }),
  updatePlannedRoute: (id: number, route: PlannedRoute) =>
    request<PlannedRoute & { warnings?: StructuredMessage[] }>(`/api/routes/${id}`, {
      method: 'PUT',
      body: JSON.stringify(route),
    }),
  deletePlannedRoute: (id: number) => request<{ deleted: boolean }>(`/api/routes/${id}`, { method: 'DELETE' }),
  exportPreviewGpx: async (route: PlannedRoute): Promise<Blob> => {
    const resp = await fetch('/api/routes/export-preview-gpx', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(route),
    });
    if (!resp.ok) {
      throw await parseErrorResponse(resp);
    }
    return resp.blob();
  },
  listGarminDevices: () =>
    request<{
      devices: { id: string; name: string; mount_path: string; target_dir: string; kind: 'newfiles' | 'gpx' }[];
      usb_supported?: boolean;
      usb_unavailable_reason?: string | null;
      garmin_connect_courses_url: string;
      garmin_explore_url: string;
    }>('/api/routes/garmin-devices'),
  sendRouteToGarmin: (route: PlannedRoute, target_dir: string) =>
    request<{
      ok: boolean;
      device_name: string;
      filename: string;
      file_path: string;
      target_dir: string;
      kind: 'newfiles' | 'gpx';
    }>('/api/routes/send-to-garmin', {
      method: 'POST',
      body: JSON.stringify({ route, target_dir }),
    }),
  importRouteFile: async (file: File, trackIndex = 0) => {
    const fd = new FormData();
    fd.append('file', file);
    const resp = await fetch(`/api/routes/import?track_index=${trackIndex}`, { method: 'POST', body: fd });
    if (!resp.ok) {
      throw await parseErrorResponse(resp);
    }
    return resp.json() as Promise<
      PlannedRoute & {
        elevation_profile: { dist_m: number; ele: number | null; lon?: number; lat?: number }[];
        total_points: number;
        anchor_count: number;
        track_names: string[];
        selected_track_index: number;
      }
    >;
  },

  snapSegment: (
    points: [number, number][],
    mode: 'trail' | 'bicycle' | 'road',
    route_start?: [number, number],
    route_end?: [number, number],
  ) =>
    request<{ coordinates: number[][]; distance_m: number; snapped: boolean; message: StructuredMessage }>(
      '/api/routes/snap-segment',
      {
        method: 'POST',
        body: JSON.stringify({
          points,
          mode,
          ...(route_start ? { route_start } : {}),
          ...(route_end ? { route_end } : {}),
        }),
      },
    ),

  geocode: (q: string) =>
    request<{ label: string; subtitle: string; lat: number; lon: number; source: string }[]>(
      `/api/routes/geocode?q=${encodeURIComponent(q)}`,
    ),

  getElevationProfile: (coordinates: number[][]) =>
    request<{
      coordinates: number[][];
      profile: { dist_m: number; ele: number | null; lon: number; lat: number }[];
      distance_m: number;
      elevation_gain_m: number;
      elevation_loss_m: number;
    }>('/api/routes/elevation-profile', { method: 'POST', body: JSON.stringify({ coordinates }) }),

  getStatus: () => request<SystemStatus>('/api/settings/status'),
  saveApiKey: (api_key: string, clear_demo = true) =>
    request<{ configured: boolean; masked: string; demo_cleared?: Record<string, number> | null }>(
      '/api/settings/api-key',
      {
        method: 'POST',
        body: JSON.stringify({ api_key, clear_demo }),
      },
    ),
  triggerSync: (days_back = 14) =>
    request<{
      activities_synced: number;
      health_days_synced: number;
      sleep_days_synced: number;
      errors: StructuredMessage[];
      warnings?: StructuredMessage[];
    }>(
      '/api/settings/sync',
      { method: 'POST', body: JSON.stringify({ days_back, include_fit_files: true }) },
    ),
  scanAlphaFolder: (force = false) =>
    request<{
      folder: string;
      imported: string[];
      skipped: string[];
      errors: StructuredMessage[];
      warnings?: StructuredMessage[];
    }>(
      force ? '/api/settings/scan-alpha-folder?force=true' : '/api/settings/scan-alpha-folder',
      { method: 'POST' },
    ),
  savePrivacy: (cfg: SystemStatus['privacy_settings']) =>
    request<SystemStatus['privacy_settings']>('/api/settings/privacy', {
      method: 'POST',
      body: JSON.stringify(cfg),
    }),
  updateAutoSync: (interval_hours: number) =>
    request<SystemStatus['auto_sync']>('/api/settings/auto-sync', {
      method: 'PUT',
      body: JSON.stringify({ interval_hours }),
    }),
  syncAll: (days_back = 7) =>
    request<{
      synced_sources: string[];
      skipped_sources: string[];
      errors: StructuredMessage[];
      warnings: StructuredMessage[];
      last_sync_at: string | null;
    }>('/api/settings/sync-all', {
      method: 'POST',
      body: JSON.stringify({ days_back, include_fit_files: true }),
    }),
  setDataMode: (mode: 'demo' | 'personal') =>
    request<{ data_mode: 'demo' | 'personal'; has_demo_data: boolean }>('/api/settings/data-mode', {
      method: 'PUT',
      body: JSON.stringify({ mode }),
    }),
  resetDemo: () => request<{ seeded: boolean }>('/api/settings/reset-demo', { method: 'POST' }),
  clearDemo: () => request<Record<string, number>>('/api/settings/clear-demo', { method: 'POST' }),
  getPriorities: () => request<SourcePriorities>('/api/settings/priorities'),
  savePriorities: (priorities: SourcePriorities) =>
    request<SourcePriorities>('/api/settings/priorities', {
      method: 'POST',
      body: JSON.stringify(priorities),
    }),

  listProviders: () => request<ProviderStatus[]>('/api/providers'),
  saveProviderCredentials: (
    provider: string,
    payload: { client_id?: string; client_secret?: string; api_key?: string },
  ) =>
    request<ProviderStatus>(`/api/providers/${providerSegment(provider)}/credentials`, {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  getProviderAuthorizeUrl: (provider: string) =>
    request<{ authorize_url: string; redirect_uri: string }>(
      `/api/providers/${providerSegment(provider)}/authorize?frontend_origin=${encodeURIComponent(window.location.origin)}`,
      { method: 'POST' },
    ),
  syncProvider: (provider: string, days_back = 14) =>
    request<Record<string, unknown>>(`/api/providers/${providerSegment(provider)}/sync?days_back=${days_back}`, {
      method: 'POST',
    }),
  disconnectProvider: (provider: string) =>
    request<{ disconnected: boolean }>(`/api/providers/${providerSegment(provider)}`, { method: 'DELETE' }),
};
