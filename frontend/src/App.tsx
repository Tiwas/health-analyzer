import { lazy, Suspense, useCallback, useEffect, useRef, useState } from 'react';
import { api } from './api/client';
import { Layout } from './components/Layout';
import { useI18n } from './i18n';
import { formatSyncAllFeedback, type SyncAllFeedback } from './utils/syncFeedback';
import type {
  ActivitySummary,
  CorrelationRow,
  DailyHealth,
  NavTab,
  OverviewResponse,
  SleepRecord,
  SystemStatus,
} from './types/garmin';

const OverviewTab = lazy(() => import('./components/OverviewTab').then((m) => ({ default: m.OverviewTab })));
const TrainingTab = lazy(() => import('./components/TrainingTab').then((m) => ({ default: m.TrainingTab })));
const SleepHealthTab = lazy(() =>
  import('./components/SleepHealthTab').then((m) => ({ default: m.SleepHealthTab })),
);
const RouteViewer3D = lazy(() => import('./components/RouteViewer3D').then((m) => ({ default: m.RouteViewer3D })));
const RoutePlanner = lazy(() => import('./components/RoutePlanner').then((m) => ({ default: m.RoutePlanner })));
const SettingsSyncTab = lazy(() =>
  import('./components/SettingsSyncTab').then((m) => ({ default: m.SettingsSyncTab })),
);

export function App() {
  const { t, locale } = useI18n();
  const [activeTab, setActiveTab] = useState<NavTab>(() => {
    const params = new URLSearchParams(window.location.search);
    return params.has('oauth_connected') || params.has('oauth_error') ? 'settings' : 'overview';
  });
  const [status, setStatus] = useState<SystemStatus | null>(null);
  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [activities, setActivities] = useState<ActivitySummary[]>([]);
  const [includeDuplicates, setIncludeDuplicates] = useState(false);
  const [dailyHealth, setDailyHealth] = useState<DailyHealth[]>([]);
  const [sleep, setSleep] = useState<SleepRecord[]>([]);
  const [correlations, setCorrelations] = useState<CorrelationRow[]>([]);
  const [selectedActivityId, setSelectedActivityId] = useState<number | null>(null);
  const [privacyMode, setPrivacyMode] = useState<boolean | null>(null);
  const [syncingAll, setSyncingAll] = useState(false);
  const [syncAllStatus, setSyncAllStatus] = useState<SyncAllFeedback | null>(null);
  const lastSyncRef = useRef<string | null>(null);
  const statusLoadedRef = useRef(false);

  const refreshAll = useCallback(async () => {
    const statusPromise = api.getStatus().then((st) => {
      lastSyncRef.current = st.last_sync_at;
      statusLoadedRef.current = true;
      setStatus(st);
      setPrivacyMode((prev) => (prev === null ? Boolean(st.privacy_settings?.enabled) : Boolean(st.privacy_settings?.enabled)));
      return st;
    });

    const results = await Promise.allSettled([
      statusPromise,
      api.getOverview(30).then(setOverview),
      api.listActivities({ include_duplicates: includeDuplicates }).then(setActivities),
      api.getDailyHealth(30).then(setDailyHealth),
      api.getSleep(30).then(setSleep),
      api.getCorrelations(30).then(setCorrelations),
    ]);
    for (const r of results) {
      if (r.status === 'rejected') {
        console.error('Failed to load dashboard section:', r.reason);
      }
    }
  }, [includeDuplicates]);

  useEffect(() => {
    refreshAll().catch((err) => console.error('Failed to load initial dashboard data:', err));
  }, [refreshAll]);

  // Automatically pick up new data produced by scheduled background syncs
  useEffect(() => {
    let checking = false;
    const checkForUpdates = async () => {
      if (checking || !statusLoadedRef.current) return;
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return;
      checking = true;
      try {
        const nextStatus = await api.getStatus();
        if (nextStatus.last_sync_at && nextStatus.last_sync_at !== lastSyncRef.current) {
          await refreshAll();
        } else {
          setStatus(nextStatus);
        }
      } catch {
        // Ignore transient polling errors
      } finally {
        checking = false;
      }
    };
    const intervalId = window.setInterval(checkForUpdates, 60_000);
    window.addEventListener('focus', checkForUpdates);
    return () => {
      window.clearInterval(intervalId);
      window.removeEventListener('focus', checkForUpdates);
    };
  }, [refreshAll]);

  const handleSyncAll = useCallback(async () => {
    if (syncingAll) return;
    setSyncingAll(true);
    setSyncAllStatus(null);
    try {
      const res = await api.syncAll(7);
      await refreshAll();
      setSyncAllStatus(formatSyncAllFeedback(res, locale));
    } catch (err) {
      setSyncAllStatus({ kind: 'err', text: (err as Error).message });
    } finally {
      setSyncingAll(false);
    }
  }, [syncingAll, refreshAll, locale]);

  const handleOpenActivity3D = (id: number) => {
    setSelectedActivityId(id);
    setActiveTab('route3d');
  };

  return (
    <Layout
      activeTab={activeTab}
      onSelectTab={setActiveTab}
      status={status}
      privacyMode={privacyMode}
      onTogglePrivacy={() =>
        setPrivacyMode((p) => !(p ?? Boolean(status?.privacy_settings?.enabled)))
      }
      onSyncAll={handleSyncAll}
      syncingAll={syncingAll}
      syncAllStatus={syncAllStatus}
    >
      <Suspense
        fallback={
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'center',
              padding: '80px 0',
              fontSize: 14,
              color: 'var(--muted)',
            }}
          >
            {t.common.loading}
          </div>
        }
      >
        {activeTab === 'overview' && (
          <OverviewTab
            data={overview}
            onOpenActivity3D={handleOpenActivity3D}
            onGoToTab={(tab) => setActiveTab(tab)}
          />
        )}
        {activeTab === 'training' && (
          <TrainingTab
            activities={activities}
            includeDuplicates={includeDuplicates}
            onToggleDuplicates={setIncludeDuplicates}
            onRefresh={refreshAll}
            onOpen3D={handleOpenActivity3D}
          />
        )}
        {activeTab === 'sleep' && (
          <SleepHealthTab sleep={sleep} health={dailyHealth} correlations={correlations} />
        )}
        {activeTab === 'route3d' && (
          <RouteViewer3D
            activities={activities}
            selectedActivityId={selectedActivityId}
            onSelectActivityId={setSelectedActivityId}
            privacyMode={privacyMode}
          />
        )}
        {activeTab === 'planner' && (
          <RoutePlanner status={status} activities={activities} onRefreshAll={refreshAll} />
        )}
        {activeTab === 'settings' && <SettingsSyncTab status={status} onRefreshAll={refreshAll} />}
      </Suspense>
    </Layout>
  );
}

export default App;
