import { Compass, Lock } from 'lucide-react';
import type { ReactNode } from 'react';
import { Link, Navigate, Route, Routes } from 'react-router-dom';
import { AppShell } from './components/AppShell';
import { useAuth } from './lib/auth';
import { useI18n, type TranslationKey } from './lib/i18n';
import { LoginPage } from './pages/LoginPage';
import { OverviewPage } from './pages/OverviewPage';

function PhasePlaceholder({
  titleKey,
  descKey,
  routeTag,
}: {
  titleKey: TranslationKey;
  descKey: TranslationKey;
  routeTag: string;
}) {
  const { t } = useI18n();
  return (
    <div className="sl-card rounded-lg p-6 space-y-3">
      <div className="flex items-center justify-between gap-2">
        <span className="font-mono text-xs px-2 py-0.5 rounded bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] font-semibold">
          {routeTag}
        </span>
        <span className="font-mono text-xs text-[var(--sl-ink-subtle)]">
          {t('common.comingSoon')}
        </span>
      </div>
      <h2 className="text-lg font-bold tracking-tight">{t(titleKey)}</h2>
      <p className="text-sm text-[var(--sl-ink-muted)] max-w-2xl">{t(descKey)}</p>
    </div>
  );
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

  return (
    <AppShell>
      <Routes>
        <Route path="/" element={<OverviewPage />} />
        <Route
          path="/datasources"
          element={
            <AdminRouteGuard>
              <PhasePlaceholder
                titleKey="placeholder.datasourcesTitle"
                descKey="placeholder.datasourcesDesc"
                routeTag="/datasources"
              />
            </AdminRouteGuard>
          }
        />
        <Route
          path="/models"
          element={
            <AdminRouteGuard>
              <PhasePlaceholder
                titleKey="placeholder.modelsTitle"
                descKey="placeholder.modelsDesc"
                routeTag="/models"
              />
            </AdminRouteGuard>
          }
        />
        <Route
          path="/playground"
          element={
            <PhasePlaceholder
              titleKey="placeholder.playgroundTitle"
              descKey="placeholder.playgroundDesc"
              routeTag="/playground"
            />
          }
        />
        <Route
          path="/audit"
          element={
            <AdminRouteGuard>
              <PhasePlaceholder
                titleKey="placeholder.auditTitle"
                descKey="placeholder.auditDesc"
                routeTag="/audit"
              />
            </AdminRouteGuard>
          }
        />
        <Route path="/login" element={<Navigate to="/" replace />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </AppShell>
  );
}
export default App;
