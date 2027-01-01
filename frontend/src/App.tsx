import { Compass, Lock } from 'lucide-react';
import type { ReactNode } from 'react';
import { Link, Navigate, Route, Routes } from 'react-router-dom';
import { AppShell } from './components/AppShell';
import { useAuth } from './lib/auth';
import { useI18n } from './lib/i18n';
import { AskAgentPage } from './pages/AskAgentPage';
import { AuditLogsPage } from './pages/AuditLogsPage';
import { DataSourcesPage } from './pages/DataSourcesPage';
import { LoginPage } from './pages/LoginPage';
import { McpTokensPage } from './pages/McpTokensPage';
import { ModelsStudioPage } from './pages/ModelsStudioPage';
import { OverviewPage } from './pages/OverviewPage';
import { PlaygroundPage } from './pages/PlaygroundPage';
import { SystemSettingsPage } from './pages/SystemSettingsPage';
import { UsersPage } from './pages/UsersPage';
import { ChangePasswordPage } from './pages/ChangePasswordPage';

function PlatformAdminRouteGuard({ children }: { children: ReactNode }) {
  const { caller } = useAuth();
  const { t } = useI18n();

  if (!caller?.is_platform_admin) {
    return (
      <div className="sl-card rounded-lg p-6 space-y-3 max-w-xl">
        <div className="flex items-center gap-2 text-[var(--sl-amber)]">
          <Lock className="w-4 h-4" />
          <h2 className="text-base font-bold">{t('common.platformAdminRequired')}</h2>
        </div>
        <p className="text-sm text-[var(--sl-ink-muted)]">
          {t('common.platformAdminRequiredDesc')}
        </p>
        <Link
          to="/"
          className="inline-flex items-center px-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] text-xs font-medium transition-colors"
        >
          {t('common.backToOverview')}
        </Link>
      </div>
    );
  }

  return <>{children}</>;
}

function AdminRouteGuard({ children }: { children: ReactNode }) {
  const { caller } = useAuth();
  const { t } = useI18n();

  if (!caller?.is_admin) {
    return (
      <div className="sl-card rounded-lg p-6 space-y-3 max-w-xl">
        <div className="flex items-center gap-2 text-[var(--sl-amber)]">
          <Lock className="w-4 h-4" />
          <h2 className="text-base font-bold">{t('common.adminRequired')}</h2>
        </div>
        <p className="text-sm text-[var(--sl-ink-muted)]">
          {t('common.adminRequiredDesc')}
        </p>
        <Link
          to="/"
          className="inline-flex items-center px-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] text-xs font-medium transition-colors"
        >
          {t('common.backToOverview')}
        </Link>
      </div>
    );
  }

  return <>{children}</>;
}

export function App() {
  const { caller, isLoading } = useAuth();
  const { t } = useI18n();

  if (isLoading) {
    return (
      <div className="min-h-screen sl-blueprint-grid flex items-center justify-center p-6">
        <div className="sl-card rounded-lg px-6 py-4 flex items-center gap-3">
          <Compass className="w-5 h-5 text-[var(--sl-accent)] animate-spin" />
          <span className="font-mono text-sm text-[var(--sl-ink-muted)]">
            {t('common.loading')}
          </span>
        </div>
      </div>
    );
  }

  if (!caller) {
    return (
      <Routes>
        <Route path="/login" element={<LoginPage />} />
        <Route path="*" element={<LoginPage />} />
      </Routes>
    );
  }

  if (caller.must_change_password) {
    return (
      <Routes>
        <Route path="/change-password" element={<ChangePasswordPage />} />
        <Route path="*" element={<Navigate to="/change-password" replace />} />
      </Routes>
    );
  }

  return (
    <AppShell>
      <Routes>
        <Route path="/" element={<OverviewPage />} />
        <Route
          path="/datasources"
          element={
            <AdminRouteGuard>
              <DataSourcesPage />
            </AdminRouteGuard>
          }
        />
        <Route
          path="/models"
          element={
            <AdminRouteGuard>
              <ModelsStudioPage />
            </AdminRouteGuard>
          }
        />
        <Route path="/playground" element={<PlaygroundPage />} />
        <Route path="/agent" element={<AskAgentPage />} />
        <Route
          path="/audit"
          element={
            <AdminRouteGuard>
              <AuditLogsPage />
            </AdminRouteGuard>
          }
        />
        <Route
          path="/users"
          element={
            <AdminRouteGuard>
              <UsersPage />
            </AdminRouteGuard>
          }
        />
        <Route
          path="/tokens"
          element={
            <AdminRouteGuard>
              <McpTokensPage />
            </AdminRouteGuard>
          }
        />
        <Route
          path="/settings"
          element={
            <PlatformAdminRouteGuard>
              <SystemSettingsPage />
            </PlatformAdminRouteGuard>
          }
        />
        <Route path="/login" element={<Navigate to="/" replace />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </AppShell>
  );
}
export default App;
