import {
  Activity,
  Compass,
  Globe,
  LayoutDashboard,
  Moon,
  RefreshCw,
  Route,
  Settings,
  Shield,
  type LucideIcon,
} from 'lucide-react';
import { APP_CONFIG } from '../config/app';
import { LOCALES, useI18n, type LocaleCode } from '../i18n';
import type { NavTab, SystemStatus } from '../types/garmin';
import type { SyncAllFeedback } from '../utils/syncFeedback';

interface LayoutProps {
  activeTab: NavTab;
  onSelectTab: (tab: NavTab) => void;
  status: SystemStatus | null;
  privacyMode: boolean | null;
  onTogglePrivacy: () => void;
  onSyncAll?: () => void;
  syncingAll?: boolean;
  syncAllStatus?: SyncAllFeedback | null;
  children: React.ReactNode;
}

export function Layout({
  activeTab,
  onSelectTab,
  status,
  privacyMode,
  onTogglePrivacy,
  onSyncAll,
  syncingAll = false,
  syncAllStatus = null,
  children,
}: LayoutProps) {
  const { t, locale, setLocale } = useI18n();

  const navItems: { id: NavTab; label: string; icon: LucideIcon }[] = [
    { id: 'overview', label: t.nav.overview, icon: LayoutDashboard },
    { id: 'training', label: t.nav.training, icon: Activity },
    { id: 'sleep', label: t.nav.sleep, icon: Moon },
    { id: 'route3d', label: t.nav.route3d, icon: Compass },
    { id: 'planner', label: t.nav.planner, icon: Route },
    { id: 'settings', label: t.nav.settings, icon: Settings },
  ];

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <div className="brand">
          <div className="brand-icon">
            <Compass size={19} />
          </div>
          <div>
            <h1>{APP_CONFIG.appName}</h1>
            <p>{t.common.appSubtitle}</p>
          </div>
        </div>

        <nav className="nav-list">
          {navItems.map((item) => {
            const Icon = item.icon;
            return (
              <button
                key={item.id}
                className={`nav-btn ${activeTab === item.id ? 'active' : ''}`}
                onClick={() => onSelectTab(item.id)}
              >
                <Icon size={17} />
                <span>{item.label}</span>
              </button>
            );
          })}
        </nav>

        <div style={{ marginTop: 'auto', display: 'flex', flexDirection: 'column', gap: 10 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
            <Globe size={14} color="#8b9bb0" />
            <select
              className="select"
              style={{ flex: 1, padding: '6px 8px', fontSize: 12 }}
              value={locale}
              aria-label={t.nav.language}
              onChange={(e) => setLocale(e.target.value as LocaleCode)}
            >
              {Object.entries(LOCALES).map(([code, meta]) => (
                <option key={code} value={code}>
                  {meta.label}
                </option>
              ))}
            </select>
          </div>

          {status?.any_source_connected && onSyncAll && (
            <>
              <button
                type="button"
                className="btn btn-sm"
                disabled={syncingAll}
                onClick={onSyncAll}
              >
                <RefreshCw size={14} />
                <span>{syncingAll ? t.nav.syncingAll : t.nav.syncAll}</span>
              </button>
              {syncAllStatus && (
                <div
                  role="status"
                  style={{
                    fontSize: 11.5,
                    lineHeight: 1.35,
                    padding: '6px 8px',
                    borderRadius: 8,
                    wordBreak: 'break-word',
                    color: syncAllStatus.kind === 'err' ? '#fca5a5' : '#86efac',
                    background:
                      syncAllStatus.kind === 'err'
                        ? 'rgba(239, 68, 68, 0.12)'
                        : 'rgba(34, 197, 94, 0.1)',
                    border:
                      syncAllStatus.kind === 'err'
                        ? '1px solid rgba(239, 68, 68, 0.35)'
                        : '1px solid rgba(34, 197, 94, 0.25)',
                  }}
                >
                  {syncAllStatus.text}
                </div>
              )}
            </>
          )}

          <button
            className={`btn btn-sm ${(privacyMode ?? Boolean(status?.privacy_settings?.enabled)) ? 'btn-active' : ''}`}
            onClick={onTogglePrivacy}
            title={t.nav.privacyTooltip}
          >
            <Shield size={14} />
            <span>
              {t.nav.privacyZone}: {(privacyMode ?? Boolean(status?.privacy_settings?.enabled)) ? t.nav.on : t.nav.off}
            </span>
          </button>

          <div className="card" style={{ padding: '10px 12px', fontSize: 12 }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 4 }}>
              <span style={{ color: 'var(--muted)' }}>{t.nav.dataSource}</span>
              <span style={{ color: status?.data_mode === 'demo' ? '#fdba74' : '#86efac', fontWeight: 600 }}>
                {status?.data_mode === 'demo' ? t.nav.demoData : t.nav.personalData}
              </span>
            </div>
            <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 4 }}>
              <span style={{ color: 'var(--muted)' }}>{t.nav.personalApi}</span>
              <span style={{ color: status?.garmin_api_configured ? '#86efac' : '#8b9bb0', fontWeight: 600 }}>
                {status?.garmin_api_configured ? t.nav.connected : t.nav.notSet}
              </span>
            </div>
            <div style={{ display: 'flex', justifyContent: 'space-between', color: 'var(--muted)' }}>
              <span>{t.nav.activities}</span>
              <span className="mono">{status?.activities_count ?? '–'}</span>
            </div>
            <div style={{ display: 'flex', justifyContent: 'space-between', color: 'var(--muted)' }}>
              <span>{t.nav.alphaTracks}</span>
              <span className="mono">{status?.alpha_activities_count ?? '–'}</span>
            </div>
          </div>
        </div>
      </aside>

      <main className="main-content">{children}</main>
    </div>
  );
}
