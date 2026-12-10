import { useEffect, useRef, useState } from 'react';
import {
  ArrowDown,
  ArrowUp,
  Check,
  Clock,
  Copy,
  Database,
  ExternalLink,
  FolderSearch,
  HelpCircle,
  KeyRound,
  Layers,
  Link2,
  LocateFixed,
  RefreshCw,
  RotateCcw,
  Shield,
  Trash2,
  Unlink,
} from 'lucide-react';
import { api } from '../api/client';
import { formatStructuredMessage, hasOwnKey, useI18n, type StructuredMessage } from '../i18n';
import type { ProviderStatus, SourcePriorities, SystemStatus } from '../types/garmin';
import { formatDateTime } from '../utils/format';
import {
  formatGeolocationError,
  getBrowserGeolocationEnabled,
  getBrowserPosition,
  setBrowserGeolocationEnabled,
} from '../utils/locationPref';

interface SettingsSyncTabProps {
  status: SystemStatus | null;
  onRefreshAll: () => Promise<void>;
}

// Any web page can send the browser to the OAuth return address (?oauth_connected=<provider>),
// so the automatic sync after OAuth only runs when this tab started the flow for that provider.
const OAUTH_PENDING_KEY = 'oauth_pending_provider';
const OAUTH2_PROVIDERS = new Set(['oura', 'withings', 'strava']);

export function SettingsSyncTab({ status, onRefreshAll }: SettingsSyncTabProps) {
  const { t, fmt, locale } = useI18n();
  const sourceLabel = (src: string) =>
    hasOwnKey(t.sources, src) ? (t.sources as Record<string, string>)[src] : src;
  const [apiKey, setApiKey] = useState('');
  const [clearDemoOnSave, setClearDemoOnSave] = useState(true);
  const [daysBack, setDaysBack] = useState(90);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const [providers, setProviders] = useState<ProviderStatus[]>([]);
  const [credInputs, setCredInputs] = useState<
    Record<string, { client_id: string; client_secret: string; api_key: string }>
  >({});
  const [priorities, setPriorities] = useState<SourcePriorities>({});

  const [privEnabled, setPrivEnabled] = useState(status?.privacy_settings.enabled ?? false);
  const [homeLat, setHomeLat] = useState(status?.privacy_settings.home_lat?.toString() ?? '');
  const [homeLon, setHomeLon] = useState(status?.privacy_settings.home_lon?.toString() ?? '');
  const [radiusM, setRadiusM] = useState(status?.privacy_settings.radius_m?.toString() ?? '300');
  const [privacyError, setPrivacyError] = useState<string | null>(null);
  const privDirtyRef = useRef({ enabled: false, homeLat: false, homeLon: false, radiusM: false });

  useEffect(() => {
    const ps = status?.privacy_settings;
    if (!ps) return;
    if (!privDirtyRef.current.enabled) setPrivEnabled(Boolean(ps.enabled));
    if (!privDirtyRef.current.homeLat) setHomeLat(ps.home_lat != null ? String(ps.home_lat) : '');
    if (!privDirtyRef.current.homeLon) setHomeLon(ps.home_lon != null ? String(ps.home_lon) : '');
    if (!privDirtyRef.current.radiusM) setRadiusM(ps.radius_m != null ? String(ps.radius_m) : '300');
  }, [status?.privacy_settings]);
  const [allowBrowserGeo, setAllowBrowserGeo] = useState(() => getBrowserGeolocationEnabled());
  const [geoBusy, setGeoBusy] = useState(false);
  const [forceAlphaRescan, setForceAlphaRescan] = useState(false);
  const [openHelp, setOpenHelp] = useState<Record<string, boolean>>({});
  const [copiedUri, setCopiedUri] = useState<string | null>(null);
  const [providerMsg, setProviderMsg] = useState<Record<string, { kind: 'ok' | 'err'; text: string }>>({});

  const toggleHelp = (key: string) =>
    setOpenHelp((prev) => ({ ...prev, [key]: !prev[key] }));

  const copyRedirectUri = async (uri: string) => {
    try {
      await navigator.clipboard.writeText(uri);
      setCopiedUri(uri);
      window.setTimeout(() => setCopiedUri((cur) => (cur === uri ? null : cur)), 2000);
    } catch {
      // ignore clipboard errors
    }
  };

  const renderHelpBox = (guideKey: string, redirectUri?: string) => {
    if (!openHelp[guideKey]) return null;
    const guidesMap = t.settings.guides as Record<string, { url: string; steps: string[] }>;
    const guide = hasOwnKey(guidesMap, guideKey) ? guidesMap[guideKey] : undefined;
    if (!guide) return null;
    return (
      <div
        style={{
          padding: '10px 12px',
          borderRadius: 10,
          background: 'rgba(56, 189, 248, 0.08)',
          border: '1px solid rgba(56, 189, 248, 0.35)',
          fontSize: 12.5,
          display: 'flex',
          flexDirection: 'column',
          gap: 7,
        }}
      >
        <ol style={{ margin: 0, paddingLeft: 18, display: 'flex', flexDirection: 'column', gap: 4 }}>
          {guide.steps.map((step, i) => (
            <li key={i}>{step}</li>
          ))}
        </ol>
        {redirectUri && (
          <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
            <span style={{ color: 'var(--muted)' }}>{t.settings.redirectUriLabel}</span>
            <code className="mono" style={{ fontSize: 11.5, wordBreak: 'break-all' }}>
              {redirectUri}
            </code>
            <button
              type="button"
              className="btn btn-sm"
              style={{ padding: '2px 7px', fontSize: 11 }}
              onClick={() => copyRedirectUri(redirectUri)}
            >
              {copiedUri === redirectUri ? <Check size={12} /> : <Copy size={12} />}
              {copiedUri === redirectUri ? ` ${t.settings.copied}` : ''}
            </button>
          </div>
        )}
        <div>
          <a
            href={guide.url}
            target="_blank"
            rel="noreferrer"
            className="btn btn-sm"
            style={{ textDecoration: 'none' }}
          >
            <ExternalLink size={12} /> {t.settings.openPortal} ({guide.url})
          </a>
        </div>
      </div>
    );
  };

  const loadProvidersAndPriorities = async (): Promise<ProviderStatus[]> => {
    const [provList, prioMap] = await Promise.all([api.listProviders(), api.getPriorities()]);
    setProviders(provList);
    setPriorities(prioMap);
    setCredInputs((prev) => {
      const next = { ...prev };
      for (const p of provList) {
        if (!next[p.provider]) {
          next[p.provider] = { client_id: p.client_id || '', client_secret: '', api_key: '' };
        }
      }
      return next;
    });
    return provList;
  };

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const connected = params.get('oauth_connected');
    const oauthError = params.get('oauth_error');
    const oauthProvider = params.get('provider') || '';
    const pendingProvider = sessionStorage.getItem(OAUTH_PENDING_KEY);
    if (connected || oauthError) {
      window.history.replaceState({}, '', window.location.pathname);
      sessionStorage.removeItem(OAUTH_PENDING_KEY);
    }
    if (oauthError) {
      const errMap = t.errors as Record<string, string>;
      if (!oauthProvider || !OAUTH2_PROVIDERS.has(oauthProvider)) {
        setError(formatStructuredMessage({ code: 'OAUTH_SIGNIN_FAILED' }, locale));
      } else {
        const safeCode =
          oauthError.startsWith('OAUTH_') && hasOwnKey(errMap, oauthError)
            ? oauthError
            : 'OAUTH_PROVIDER_ERROR';
        setError(
          formatStructuredMessage(
            {
              code: safeCode,
              params: { provider: sourceLabel(oauthProvider) },
            },
            locale,
          ),
        );
      }
    }
    loadProvidersAndPriorities()
      .then((provList) => {
        const startedHere = connected !== null && connected === pendingProvider;
        if (startedHere && provList.some((p) => p.provider === connected && p.connected)) {
          handleSyncProvider(connected);
        }
      })
      .catch(() => {});
  }, []);

  const runAction = async (
    action: () => Promise<string | void>,
    opts?: { provider?: string; clearMessage?: boolean },
  ) => {
    setBusy(true);
    setError(null);
    if (opts?.clearMessage !== false) setMessage(null);
    try {
      const okText = await action();
      if (okText) {
        setMessage(okText);
        if (opts?.provider) {
          setProviderMsg((prev) => ({ ...prev, [opts.provider!]: { kind: 'ok', text: okText } }));
        }
      }
    } catch (e) {
      const errText = (e as Error).message;
      setError(errText);
      if (opts?.provider) {
        setProviderMsg((prev) => ({ ...prev, [opts.provider!]: { kind: 'err', text: errText } }));
      }
    } finally {
      setBusy(false);
    }
  };

  const handleSaveKey = () =>
    runAction(async () => {
      const res = await api.saveApiKey(apiKey, clearDemoOnSave);
      setApiKey('');
      const msg = res.configured ? fmt(t.settings.keySaved, { masked: res.masked }) : t.settings.keyRemoved;
      await onRefreshAll();
      return res.demo_cleared ? `${msg} ${t.settings.demoClearedMsg}` : msg;
    });

  const handleSync = () =>
    runAction(async () => {
      const res = await api.triggerSync(daysBack);
      const issues = [...(res.errors || []), ...(res.warnings || [])].map((item) =>
        formatStructuredMessage(item, locale),
      );
      await onRefreshAll();
      return (
        fmt(t.settings.syncDone, {
          acts: res.activities_synced,
          health: res.health_days_synced,
          sleep: res.sleep_days_synced,
        }) + (issues.length ? ` (${issues.join(' | ')})` : '')
      );
    });

  const handleSaveProviderCreds = (provider: string) =>
    runAction(
      async () => {
        const inp = credInputs[provider] || { client_id: '', client_secret: '', api_key: '' };
        await api.saveProviderCredentials(provider, inp);
        await loadProvidersAndPriorities();
        return fmt(t.settings.credsSavedOk, { provider: sourceLabel(provider) });
      },
      { provider },
    );

  const handleConnectOAuth = async (provider: string) => {
    const inp = credInputs[provider] || { client_id: '', client_secret: '', api_key: '' };
    setBusy(true);
    setError(null);
    try {
      // Save any typed credentials automatically before starting OAuth2 flow
      if (inp.client_id.trim() || inp.client_secret.trim()) {
        await api.saveProviderCredentials(provider, inp);
      }
      const { authorize_url } = await api.getProviderAuthorizeUrl(provider);
      sessionStorage.setItem(OAUTH_PENDING_KEY, provider);
      window.location.href = authorize_url;
    } catch (e) {
      const errText = (e as Error).message;
      setError(errText);
      setProviderMsg((prev) => ({ ...prev, [provider]: { kind: 'err', text: errText } }));
      setBusy(false);
    }
  };

  const handleSyncProvider = (provider: string) =>
    runAction(
      async () => {
        const res = await api.syncProvider(provider, daysBack);
        await loadProvidersAndPriorities();
        await onRefreshAll();
        const errs = Array.isArray(res.errors) ? (res.errors as StructuredMessage[]) : [];
        const warns = Array.isArray(res.warnings) ? (res.warnings as StructuredMessage[]) : [];
        const issues = [...errs, ...warns].map((item) => formatStructuredMessage(item, locale));
        return (
          fmt(t.settings.providerSynced, { provider: sourceLabel(provider) }) +
          (issues.length ? ` (${issues.join(' | ')})` : '')
        );
      },
      { provider },
    );

  const handleDisconnectProvider = (provider: string) =>
    runAction(
      async () => {
        await api.disconnectProvider(provider);
        await loadProvidersAndPriorities();
      },
      { clearMessage: false },
    );

  const movePriority = (domain: string, index: number, delta: -1 | 1) => {
    setPriorities((prev) => {
      const list = [...(prev[domain] || [])];
      const target = index + delta;
      if (target < 0 || target >= list.length) return prev;
      [list[index], list[target]] = [list[target], list[index]];
      return { ...prev, [domain]: list };
    });
  };

  const handleSavePriorities = () =>
    runAction(async () => {
      const saved = await api.savePriorities(priorities);
      setPriorities(saved);
      await onRefreshAll();
      return t.settings.prioritiesSaved;
    });

  const handleScanAlpha = () =>
    runAction(async () => {
      const res = await api.scanAlphaFolder(forceAlphaRescan);
      const issues = [...(res.errors || []), ...(res.warnings || [])].map((item) =>
        formatStructuredMessage(item, locale),
      );
      await onRefreshAll();
      return (
        fmt(t.settings.scanDone, {
          folder: res.folder,
          imported: res.imported.length,
          skipped: res.skipped.length,
        }) + (issues.length ? ` (${issues.join(', ')})` : '')
      );
    });

  const handleSavePrivacy = () => {
    setPrivacyError(null);
    const parseDecimal = (raw: string) => Number(raw.trim().replace(',', '.'));

    const latRaw = homeLat.trim();
    const lonRaw = homeLon.trim();
    let parsedLat: number | null = null;
    let parsedLon: number | null = null;

    if ((latRaw !== '') !== (lonRaw !== '')) {
      setPrivacyError(t.settings.privacyCoordsPairInvalid);
      setError(t.settings.privacyCoordsPairInvalid);
      return;
    }
    if (latRaw !== '' && lonRaw !== '') {
      parsedLat = parseDecimal(latRaw);
      parsedLon = parseDecimal(lonRaw);
      if (
        !Number.isFinite(parsedLat) ||
        !Number.isFinite(parsedLon) ||
        parsedLat < -90 ||
        parsedLat > 90 ||
        parsedLon < -180 ||
        parsedLon > 180
      ) {
        setPrivacyError(t.settings.privacyCoordsRangeInvalid);
        setError(t.settings.privacyCoordsRangeInvalid);
        return;
      }
    }

    const radRaw = radiusM.trim();
    const parsedRadius = parseDecimal(radRaw);
    if (radRaw === '' || !Number.isFinite(parsedRadius) || parsedRadius <= 0 || parsedRadius > 10000) {
      setPrivacyError(t.settings.privacyRadiusInvalid);
      setError(t.settings.privacyRadiusInvalid);
      return;
    }

    return runAction(
      async () => {
        await api.savePrivacy({
          enabled: privEnabled,
          home_lat: parsedLat,
          home_lon: parsedLon,
          radius_m: parsedRadius,
        });
        privDirtyRef.current = { enabled: false, homeLat: false, homeLon: false, radiusM: false };
        await onRefreshAll();
        return t.settings.privacySaved;
      },
      { clearMessage: false },
    );
  };

  const handleUseBrowserHomeCoords = async () => {
    setGeoBusy(true);
    setError(null);
    try {
      const pos = await getBrowserPosition();
      privDirtyRef.current.homeLat = true;
      privDirtyRef.current.homeLon = true;
      setHomeLat(pos.lat.toFixed(6));
      setHomeLon(pos.lon.toFixed(6));
    } catch (e) {
      const errText = formatGeolocationError((e as Error).message, t);
      setError(fmt(t.settings.browserLocationErr, { error: errText }));
    } finally {
      setGeoBusy(false);
    }
  };

  const handleSetDataMode = (mode: 'demo' | 'personal') =>
    runAction(async () => {
      await api.setDataMode(mode);
      await onRefreshAll();
      return mode === 'demo' ? t.settings.modeSwitchedDemo : t.settings.modeSwitchedPersonal;
    });

  const handleClearDemo = () =>
    runAction(async () => {
      await api.clearDemo();
      await onRefreshAll();
      return t.settings.demoClearedMsg;
    });

  const handleResetDemo = () =>
    runAction(async () => {
      await api.resetDemo();
      await onRefreshAll();
      return t.settings.demoSeededMsg;
    });

  const handleAutoSyncIntervalChange = (hours: number) =>
    runAction(async () => {
      await api.updateAutoSync(hours);
      await onRefreshAll();
      return t.settings.autoSyncSaved;
    });

  const handleSyncAll = () =>
    runAction(async () => {
      const res = await api.syncAll(7);
      await loadProvidersAndPriorities();
      await onRefreshAll();
      const errs = (res.errors || []).map((item) => formatStructuredMessage(item, locale));
      if (res.synced_sources.length === 0 && errs.length === 0) {
        return t.settings.syncAllNone;
      }
      const labels = res.synced_sources.map((s) => sourceLabel(s)).join(', ');
      const okPart = res.synced_sources.length > 0 ? fmt(t.settings.syncAllDone, { sources: labels }) : '';
      return [okPart, errs.length ? `(${errs.join(' | ')})` : ''].filter(Boolean).join(' ');
    });

  return (
    <>
      <div className="page-header">
        <div>
          <h2 className="page-title">{t.settings.title}</h2>
          <p className="page-subtitle">{t.settings.subtitle}</p>
        </div>
      </div>

      {message && <div className="alert alert-success">{message}</div>}
      {error && <div className="alert alert-error">{error}</div>}

      <div className="grid-2">
        <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          <div className="card-title">
            <span>{t.settings.apiCardTitle}</span>
            <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
              <button
                type="button"
                className={`btn btn-sm ${openHelp.garmin ? 'btn-active' : ''}`}
                style={{ padding: '3px 7px' }}
                onClick={() => toggleHelp('garmin')}
                title={t.settings.helpBtnTitle}
              >
                <HelpCircle size={14} />
              </button>
              <KeyRound size={15} />
            </div>
          </div>
          {renderHelpBox('garmin')}
          <p style={{ margin: 0, fontSize: 13, color: 'var(--muted)' }}>
            {t.settings.apiHelp}{' '}
            <span className="mono">{status?.garmin_api_key_masked || t.settings.notSet}</span>
          </p>
          <div style={{ display: 'flex', gap: 8 }}>
            <input
              type="password"
              className="input"
              style={{ flex: 1 }}
              placeholder={t.settings.apiPlaceholder}
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
            />
            <button className="btn btn-primary" disabled={busy} onClick={handleSaveKey}>
              {t.settings.saveKey}
            </button>
          </div>
          <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12.5, color: 'var(--muted)' }}>
            <input
              type="checkbox"
              checked={clearDemoOnSave}
              onChange={(e) => setClearDemoOnSave(e.target.checked)}
            />
            {t.settings.clearDemoOnSave}
          </label>
          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center', marginTop: 4 }}>
            <label style={{ fontSize: 13, color: 'var(--muted)' }}>{t.settings.daysBack}</label>
            <input
              type="number"
              min={1}
              max={3650}
              className="input"
              style={{ width: 82 }}
              value={daysBack}
              onChange={(e) => setDaysBack(Number(e.target.value))}
            />
            {[14, 30, 90, 365, 1095].map((d) => (
              <button
                key={d}
                type="button"
                className={`btn btn-sm ${daysBack === d ? 'btn-active' : ''}`}
                style={{ padding: '4px 8px', fontSize: 11.5 }}
                onClick={() => setDaysBack(d)}
              >
                {d >= 365
                  ? fmt(t.common.yearsShort, { val: d / 365 })
                  : fmt(t.common.daysShort, { val: d })}
              </button>
            ))}
            <button
              className="btn btn-primary btn-sm"
              disabled={busy || !status?.garmin_api_configured}
              onClick={handleSync}
            >
              <RefreshCw size={14} /> {t.settings.syncNow}
            </button>
          </div>
          <div style={{ fontSize: 12, color: 'var(--muted)' }}>
            {t.settings.lastSync} <span className="mono">{status?.last_sync_at || t.settings.never}</span>
          </div>
        </div>

        <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          <div className="card-title">
            <span>{t.settings.dataModeTitle}</span>
            <Database size={15} />
          </div>
          <p style={{ margin: 0, fontSize: 13, color: 'var(--muted)' }}>
            {status?.data_mode === 'demo'
              ? t.settings.dataModeDemoDesc
              : status?.has_demo_data
                ? t.settings.dataModeHiddenDemoDesc
                : t.settings.dataModePersonalDesc}
          </p>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
            <button
              className={`btn ${status?.data_mode === 'personal' ? 'btn-active' : ''}`}
              disabled={busy || status?.data_mode === 'personal'}
              onClick={() => handleSetDataMode('personal')}
            >
              {t.settings.switchPersonalBtn}
            </button>
            <button
              className={`btn ${status?.data_mode === 'demo' ? 'btn-active' : ''}`}
              disabled={busy || status?.data_mode === 'demo'}
              onClick={() => handleSetDataMode('demo')}
            >
              {t.settings.switchDemoBtn}
            </button>
          </div>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
            <button
              className="btn btn-sm"
              disabled={busy || !status?.has_demo_data}
              onClick={handleClearDemo}
            >
              <Trash2 size={14} /> {t.settings.useOwnDataBtn}
            </button>
            <button
              className="btn btn-sm"
              disabled={busy}
              onClick={handleResetDemo}
            >
              <RotateCcw size={14} /> {t.settings.loadDemoBtn}
            </button>
          </div>

          <div style={{ borderTop: '1px solid var(--border)', paddingTop: 12, marginTop: 4 }}>
            <div className="card-title" style={{ marginBottom: 8 }}>
              <span>{t.settings.alphaTitle}</span>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                <button
                  type="button"
                  className={`btn btn-sm ${openHelp.alpha ? 'btn-active' : ''}`}
                  style={{ padding: '3px 7px' }}
                  onClick={() => toggleHelp('alpha')}
                  title={t.settings.helpBtnTitle}
                >
                  <HelpCircle size={14} />
                </button>
                <FolderSearch size={15} />
              </div>
            </div>
            {renderHelpBox('alpha')}
            <p style={{ margin: '0 0 8px', fontSize: 12.5, color: 'var(--muted)' }}>
              {t.settings.alphaHelp}
            </p>
            <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
              <div
                className="mono"
                style={{
                  flex: 1,
                  fontSize: 12,
                  padding: '8px 10px',
                  background: 'var(--surface-2)',
                  borderRadius: 8,
                  overflow: 'hidden',
                  textOverflow: 'ellipsis',
                }}
              >
                {status?.alpha_import_dir || './data/alpha_imports'}
              </div>
              <label style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 12, color: 'var(--muted)' }}>
                <input
                  type="checkbox"
                  checked={forceAlphaRescan}
                  onChange={(e) => setForceAlphaRescan(e.target.checked)}
                />
                {t.settings.forceAlphaRescan}
              </label>
              <button className="btn btn-primary" disabled={busy} onClick={handleScanAlpha}>
                <FolderSearch size={14} /> {t.settings.scanAlpha}
              </button>
            </div>
          </div>
        </div>
      </div>

      {/* Automatic Background Sync */}
      <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
        <div className="card-title">
          <span>{t.settings.autoSyncTitle}</span>
          <Clock size={15} />
        </div>
        <p style={{ margin: 0, fontSize: 13, color: 'var(--muted)' }}>{t.settings.autoSyncHelp}</p>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center' }}>
          <label htmlFor="auto-sync-interval" style={{ fontSize: 13, color: 'var(--muted)' }}>
            {t.settings.autoSyncIntervalLabel}
          </label>
          <select
            id="auto-sync-interval"
            className="select"
            value={status?.auto_sync?.interval_hours ?? 0}
            disabled={busy}
            onChange={(e) => handleAutoSyncIntervalChange(Number(e.target.value))}
          >
            <option value={0}>{t.settings.autoSyncOff}</option>
            {[1, 3, 6, 12, 24].map((h) => (
              <option key={h} value={h}>
                {fmt(t.settings.autoSyncEveryHours, { hours: h })}
              </option>
            ))}
          </select>
          <button
            type="button"
            className="btn btn-primary btn-sm"
            disabled={busy || !status?.any_source_connected}
            onClick={handleSyncAll}
          >
            <RefreshCw size={14} /> {t.settings.syncAllBtn}
          </button>
        </div>
        <div style={{ fontSize: 12, color: 'var(--muted)', display: 'flex', flexWrap: 'wrap', gap: 14 }}>
          <span>
            {t.settings.lastSync}{' '}
            <span className="mono">
              {status?.last_sync_at ? formatDateTime(status.last_sync_at, locale) : t.settings.never}
            </span>
          </span>
          {(status?.auto_sync?.interval_hours ?? 0) > 0 && status?.auto_sync?.next_auto_sync_at && (
            <span>
              {t.settings.nextAutoSync}{' '}
              <span className="mono">{formatDateTime(status.auto_sync.next_auto_sync_at, locale)}</span>
            </span>
          )}
        </div>
      </div>

      {/* Multi-provider OAuth 2.0 & API Connections */}
      <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
        <div className="card-title">
          <span>{t.settings.oauthProvidersTitle}</span>
          <Link2 size={15} />
        </div>
        <p style={{ margin: 0, fontSize: 13, color: 'var(--muted)' }}>{t.settings.oauthProvidersHelp}</p>

        <div className="grid-2">
          {providers.map((p) => {
            const inp = credInputs[p.provider] || { client_id: '', client_secret: '', api_key: '' };
            return (
              <div
                key={p.provider}
                style={{
                  padding: 14,
                  borderRadius: 12,
                  background: 'var(--surface-2)',
                  border: '1px solid var(--border)',
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 9,
                }}
              >
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                  <strong style={{ fontSize: 14 }}>{p.label}</strong>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                    <button
                      type="button"
                      className={`btn btn-sm ${openHelp[p.provider] ? 'btn-active' : ''}`}
                      style={{ padding: '3px 7px' }}
                      onClick={() => toggleHelp(p.provider)}
                      title={t.settings.helpBtnTitle}
                    >
                      <HelpCircle size={13} />
                    </button>
                    <span
                      className={`badge ${
                        p.connected ? 'badge-green' : p.credentials_configured ? 'badge-watch' : ''
                      }`}
                    >
                      {p.connected
                        ? t.nav.connected
                        : p.credentials_configured
                          ? t.nav.keysSaved
                          : t.nav.notSet}
                    </span>
                  </div>
                </div>
                {renderHelpBox(p.provider, p.redirect_uri)}

                {p.auth_type === 'oauth2' ? (
                  <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                    <input
                      className="input"
                      style={{ flex: 1, minWidth: 120, fontSize: 12 }}
                      placeholder={t.settings.clientIdPlaceholder}
                      value={inp.client_id}
                      onChange={(e) => {
                        const val = e.target.value;
                        setCredInputs((prev) => {
                          const cur = prev[p.provider] || { client_id: '', client_secret: '', api_key: '' };
                          return { ...prev, [p.provider]: { ...cur, client_id: val } };
                        });
                      }}
                    />
                    <input
                      type="password"
                      className="input"
                      style={{ flex: 1, minWidth: 120, fontSize: 12 }}
                      placeholder={t.settings.clientSecretPlaceholder}
                      value={inp.client_secret}
                      onChange={(e) => {
                        const val = e.target.value;
                        setCredInputs((prev) => {
                          const cur = prev[p.provider] || { client_id: '', client_secret: '', api_key: '' };
                          return { ...prev, [p.provider]: { ...cur, client_secret: val } };
                        });
                      }}
                    />
                  </div>
                ) : (
                  <input
                    type="password"
                    className="input"
                    style={{ fontSize: 12 }}
                    placeholder={t.settings.apiKeyPlaceholder}
                    value={inp.api_key}
                    onChange={(e) => {
                      const val = e.target.value;
                      setCredInputs((prev) => {
                        const cur = prev[p.provider] || { client_id: '', client_secret: '', api_key: '' };
                        return { ...prev, [p.provider]: { ...cur, api_key: val } };
                      });
                    }}
                  />
                )}

                <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                  <button
                    type="button"
                    className="btn btn-sm"
                    disabled={busy}
                    onClick={() => handleSaveProviderCreds(p.provider)}
                  >
                    {t.settings.saveCreds}
                  </button>
                  {p.auth_type === 'oauth2' && (
                    <button
                      type="button"
                      className="btn btn-sm btn-primary"
                      disabled={
                        busy ||
                        (!p.credentials_configured && !(inp.client_id.trim() && inp.client_secret.trim()))
                      }
                      onClick={() => handleConnectOAuth(p.provider)}
                    >
                      <ExternalLink size={12} />{' '}
                      {p.connected ? t.settings.reconnectOAuth : t.settings.connectOAuth}
                    </button>
                  )}
                  <button
                    type="button"
                    className="btn btn-sm"
                    disabled={busy || !p.connected}
                    onClick={() => handleSyncProvider(p.provider)}
                  >
                    <RefreshCw size={12} /> {t.settings.syncNow}
                  </button>
                  {p.connected && (
                    <button
                      type="button"
                      className="btn btn-sm"
                      disabled={busy}
                      onClick={() => handleDisconnectProvider(p.provider)}
                      title={t.settings.disconnect}
                    >
                      <Unlink size={12} />
                    </button>
                  )}
                </div>

                {providerMsg[p.provider] && (
                  <div
                    className={`alert ${providerMsg[p.provider].kind === 'err' ? 'alert-error' : 'alert-success'}`}
                    style={{ padding: '6px 10px', fontSize: 12 }}
                  >
                    {providerMsg[p.provider].text}
                  </div>
                )}

                <div style={{ fontSize: 11.5, color: 'var(--muted)' }}>
                  {t.settings.lastSync} <span className="mono">{p.last_sync_at || t.settings.never}</span>
                </div>
              </div>
            );
          })}
        </div>
      </div>

      {/* Per-domain source priorities */}
      <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
        <div className="card-title">
          <span>{t.settings.prioritiesTitle}</span>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            <Layers size={15} />
            <button className="btn btn-sm btn-primary" disabled={busy} onClick={handleSavePriorities}>
              {t.settings.savePriorities}
            </button>
          </div>
        </div>
        <p style={{ margin: 0, fontSize: 13, color: 'var(--muted)' }}>{t.settings.prioritiesHelp}</p>

        <div className="grid-2">
          {Object.entries(priorities).map(([domain, list]) => (
            <div
              key={domain}
              style={{
                padding: 12,
                borderRadius: 11,
                background: 'var(--surface-2)',
                border: '1px solid var(--border)',
                display: 'flex',
                flexDirection: 'column',
                gap: 6,
              }}
            >
              <div style={{ fontWeight: 600, fontSize: 13, marginBottom: 2 }}>
                {hasOwnKey(t.settings.domains, domain)
                  ? (t.settings.domains as Record<string, string>)[domain]
                  : domain}
              </div>
              {list.map((src, idx) => {
                const prov = providers.find((p) => p.provider === src);
                const configured =
                  src === 'garmin_api'
                    ? Boolean(status?.garmin_api_configured)
                    : src === 'demo'
                      ? Boolean(status?.has_demo_data)
                      : prov
                        ? prov.auth_type === 'api_key'
                          ? Boolean(prov.connected || prov.credentials_configured)
                          : Boolean(prov.connected)
                        : true;
                return (
                  <div
                    key={src}
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      padding: '5px 8px',
                      borderRadius: 7,
                      background: configured ? 'var(--surface)' : 'rgba(15, 23, 32, 0.45)',
                      opacity: configured ? 1 : 0.48,
                      fontSize: 12.5,
                    }}
                  >
                    <span style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                      <span className="mono" style={{ color: 'var(--muted)', marginRight: 2 }}>
                        #{idx + 1}
                      </span>
                      <span style={{ color: configured ? 'var(--text)' : 'var(--muted)' }}>
                        {sourceLabel(src)}
                      </span>
                      {!configured && (
                        <span
                          style={{
                            fontSize: 10.5,
                            color: 'var(--muted)',
                            border: '1px solid var(--border)',
                            borderRadius: 5,
                            padding: '1px 5px',
                          }}
                        >
                          {t.settings.sourceNotConnected}
                        </span>
                      )}
                    </span>
                    <div style={{ display: 'flex', gap: 4 }}>
                      <button
                        type="button"
                        className="btn btn-sm"
                        style={{ padding: '2px 5px' }}
                        disabled={idx === 0}
                        onClick={() => movePriority(domain, idx, -1)}
                      >
                        <ArrowUp size={12} />
                      </button>
                      <button
                        type="button"
                        className="btn btn-sm"
                        style={{ padding: '2px 5px' }}
                        disabled={idx === list.length - 1}
                        onClick={() => movePriority(domain, idx, 1)}
                      >
                        <ArrowDown size={12} />
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
          ))}
        </div>
      </div>

      <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
        <div className="card-title">
          <span>{t.settings.privacyTitle}</span>
          <Shield size={15} />
        </div>
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center' }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 13 }}>
            <input
              type="checkbox"
              checked={privEnabled}
              onChange={(e) => {
                privDirtyRef.current.enabled = true;
                setPrivEnabled(e.target.checked);
              }}
            />
            {t.settings.privacyEnable}
          </label>
          <input
            className="input"
            placeholder={t.settings.homeLat}
            value={homeLat}
            onChange={(e) => {
              privDirtyRef.current.homeLat = true;
              setHomeLat(e.target.value);
            }}
          />
          <input
            className="input"
            placeholder={t.settings.homeLon}
            value={homeLon}
            onChange={(e) => {
              privDirtyRef.current.homeLon = true;
              setHomeLon(e.target.value);
            }}
          />
          <input
            className="input"
            style={{ width: 120 }}
            placeholder={t.settings.radiusM}
            value={radiusM}
            onChange={(e) => {
              privDirtyRef.current.radiusM = true;
              setRadiusM(e.target.value);
            }}
          />
          <button
            type="button"
            className="btn btn-sm"
            disabled={geoBusy}
            onClick={handleUseBrowserHomeCoords}
          >
            <LocateFixed size={13} /> {t.settings.useBrowserCoords}
          </button>
          <button className="btn btn-primary" disabled={busy || !status} onClick={handleSavePrivacy}>
            {t.settings.savePrivacy}
          </button>
        </div>
        {privacyError && (
          <div className="alert alert-error" style={{ padding: '8px 12px', fontSize: 12.5 }}>
            {privacyError}
          </div>
        )}

        <div style={{ borderTop: '1px solid var(--border)', paddingTop: 10 }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 13, fontWeight: 500 }}>
            <input
              type="checkbox"
              checked={allowBrowserGeo}
              onChange={(e) => {
                const next = e.target.checked;
                setAllowBrowserGeo(next);
                setBrowserGeolocationEnabled(next);
              }}
            />
            <span>{t.settings.allowBrowserLocation}</span>
          </label>
          <p style={{ margin: '4px 0 0 22px', fontSize: 12, color: 'var(--muted)' }}>
            {t.settings.allowBrowserLocationHelp}
          </p>
        </div>
      </div>
    </>
  );
}
