import { useCallback, useEffect, useState } from 'react';
import { api } from './api/client';
import { Layout } from './components/Layout';
import { OverviewTab } from './components/OverviewTab';
import { RoutePlanner } from './components/RoutePlanner';
import { RouteViewer3D } from './components/RouteViewer3D';
import { SettingsSyncTab } from './components/SettingsSyncTab';
import { SleepHealthTab } from './components/SleepHealthTab';
import { TrainingTab } from './components/TrainingTab';
import type {
  ActivitySummary,
  CorrelationRow,
  DailyHealth,
  NavTab,
  OverviewResponse,
  SleepRecord,
  SystemStatus,
} from './types/garmin';

export function App() {
  const [activeTab, setActiveTab] = useState<NavTab>(() => {
    const params = new URLSearchParams(window.location.search);
    return params.has('oauth_connected') ? 'settings' : 'overview';
  });
  const [status, setStatus] = useState<SystemStatus | null>(null);
  const [overview, setOverview] = useState<OverviewResponse | null>(null);
  const [activities, setActivities] = useState<ActivitySummary[]>([]);
  const [includeDuplicates, setIncludeDuplicates] = useState(false);
  const [dailyHealth, setDailyHealth] = useState<DailyHealth[]>([]);
  const [sleep, setSleep] = useState<SleepRecord[]>([]);
  const [correlations, setCorrelations] = useState<CorrelationRow[]>([]);
  const [selectedActivityId, setSelectedActivityId] = useState<number | null>(null);
  const [privacyMode, setPrivacyMode] = useState(false);

  const refreshAll = useCallback(async () => {
    const [st, ov, acts, dh, sl, corr] = await Promise.all([
      api.getStatus(),
      api.getOverview(30),
      api.listActivities({ include_duplicates: includeDuplicates }),
      api.getDailyHealth(30),
      api.getSleep(30),
      api.getCorrelations(30),
    ]);
    setStatus(st);
    setOverview(ov);
    setActivities(acts);
    setDailyHealth(dh);
    setSleep(sl);
    setCorrelations(corr);
    setPrivacyMode(Boolean(st.privacy_settings?.enabled));
  }, [includeDuplicates]);

  useEffect(() => {
    refreshAll().catch((err) => console.error('Failed to load initial dashboard data:', err));
  }, [refreshAll]);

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
      onTogglePrivacy={() => setPrivacyMode((p) => !p)}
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
      {activeTab === 'planner' && <RoutePlanner status={status} activities={activities} />}
      {activeTab === 'settings' && <SettingsSyncTab status={status} onRefreshAll={refreshAll} />}
    </Layout>
  );
}

export default App;
