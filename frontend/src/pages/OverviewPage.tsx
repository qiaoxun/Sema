import { useQuery } from '@tanstack/react-query';
import {
  Activity,
  ArrowUpRight,
  CheckCircle2,
  Database,
  FileCode2,
  Lock,
  RefreshCw,
  ScrollText,
  Server,
  Terminal,
  AlertTriangle,
} from 'lucide-react';
import { Link } from 'react-router-dom';
import {
  ApiError,
  apiFetch,
  type AuditQueryPage,
  type DatasourcePublic,
  type DomainSummary,
  type HealthzResponse,
  type ReadyzResponse,
} from '../lib/api';
import { useAuth } from '../lib/auth';
import { useI18n, type TranslationKey } from '../lib/i18n';

interface WorkflowStep {
  step: string;
  to: string;
  titleKey: TranslationKey;
  descKey: TranslationKey;
  icon: typeof Database;
  adminOnly: boolean;
}

const FLOW_A_STEPS: WorkflowStep[] = [
  {
    step: '01',
    to: '/datasources',
    titleKey: 'overview.step1Title',
    descKey: 'overview.step1Desc',
    icon: Database,
    adminOnly: true,
  },
  {
    step: '02',
    to: '/models',
    titleKey: 'overview.step2Title',
    descKey: 'overview.step2Desc',
    icon: FileCode2,
    adminOnly: true,
  },
  {
    step: '03',
    to: '/playground',
    titleKey: 'overview.step3Title',
    descKey: 'overview.step3Desc',
    icon: Terminal,
    adminOnly: false,
  },
  {
    step: '04',
    to: '/audit',
    titleKey: 'overview.step4Title',
    descKey: 'overview.step4Desc',
    icon: ScrollText,
    adminOnly: true,
  },
];

function isReadyzPayload(val: unknown): val is ReadyzResponse {
  return (
    typeof val === 'object' &&
    val !== null &&
    'status' in val &&
    typeof (val as { status: unknown }).status === 'string'
  );
}

export function OverviewPage() {
  const { caller } = useAuth();
  const { t } = useI18n();
  const isAdmin = Boolean(caller?.is_admin);

  const healthQuery = useQuery({
    queryKey: ['healthz'],
    queryFn: () => apiFetch<HealthzResponse>('/healthz', { skipAuth: true }),
    refetchInterval: 30_000,
  });

  const readyQuery = useQuery({
    queryKey: ['readyz'],
    queryFn: async (): Promise<ReadyzResponse> => {
      try {
        return await apiFetch<ReadyzResponse>('/readyz', { skipAuth: true });
      } catch (err) {
        if (err instanceof ApiError && err.status === 503 && isReadyzPayload(err.raw)) {
          return err.raw;
        }
        throw err;
      }
    },
    refetchInterval: 30_000,
  });

  const datasourcesQuery = useQuery({
    queryKey: ['admin', 'datasources'],
    queryFn: () => apiFetch<DatasourcePublic[]>('/api/v1/admin/datasources'),
    enabled: isAdmin,
  });

  const modelsQuery = useQuery({
    queryKey: ['admin', 'models'],
    queryFn: () => apiFetch<DomainSummary[]>('/api/v1/admin/models'),
    enabled: isAdmin,
  });

  const auditQuery = useQuery({
    queryKey: ['admin', 'audit', 'overview'],
    queryFn: () => apiFetch<AuditQueryPage>('/api/v1/admin/audit/queries?limit=5&offset=0'),
    enabled: isAdmin,
  });

  const healthOk = healthQuery.data?.status === 'ok';
  const readyOk = readyQuery.data?.status === 'ready';
  const publishedDomainsCount =
    modelsQuery.data?.filter((d) => d.published_version_id !== null).length ?? 0;

  function handleRefreshAll() {
    void healthQuery.refetch();
    void readyQuery.refetch();
    if (isAdmin) {
      void datasourcesQuery.refetch();
      void modelsQuery.refetch();
      void auditQuery.refetch();
    }
  }

  return (
    <div className="space-y-6">
      {/* Page Header */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
        <div>
          <h2 className="text-xl font-bold tracking-tight">{t('overview.title')}</h2>
          <p className="mt-1 text-sm text-[var(--sl-ink-muted)]">
            {t('overview.subtitle')}
          </p>
        </div>

        <button
          type="button"
          onClick={handleRefreshAll}
          className="self-start inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] hover:border-[var(--sl-accent)] text-xs font-medium text-[var(--sl-ink)] transition-colors"
        >
          <RefreshCw className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
          <span>{t('common.refresh')}</span>
        </button>
      </div>

      {/* Health & Readiness Probes */}
      <section className="space-y-3">
        <div className="flex items-center gap-2 text-xs font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
          <Server className="w-3.5 h-3.5" />
          <span>{t('overview.healthTitle')}</span>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {/* /healthz */}
          <div className="sl-card rounded-lg p-4 flex items-center justify-between gap-4">
            <div className="space-y-1">
              <div className="text-xs font-mono text-[var(--sl-ink-muted)]">
                {t('overview.liveness')}
              </div>
              <div
                data-testid="healthz-status"
                className="text-lg font-mono font-semibold flex items-center gap-2"
              >
                {healthQuery.isLoading ? (
                  <span className="text-[var(--sl-ink-subtle)]">…</span>
                ) : healthOk ? (
                  <>
                    <CheckCircle2 className="w-4 h-4 text-[var(--sl-emerald)]" />
                    <span className="text-[var(--sl-emerald)]">
                      {healthQuery.data?.status ?? 'ok'}
                    </span>
                  </>
                ) : (
                  <>
                    <AlertTriangle className="w-4 h-4 text-[var(--sl-crimson)]" />
                    <span className="text-[var(--sl-crimson)]">
                      {t('common.statusUnavailable')}
                    </span>
                  </>
                )}
              </div>
            </div>
            <span
              className={`px-2 py-1 rounded font-mono text-[11px] font-semibold ${
                healthOk
                  ? 'bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)]'
                  : 'bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)]'
              }`}
            >
              {healthOk ? t('common.statusOk') : t('common.statusUnavailable')}
            </span>
          </div>

          {/* /readyz */}
          <div className="sl-card rounded-lg p-4 flex items-center justify-between gap-4">
            <div className="space-y-1 min-w-0">
              <div className="text-xs font-mono text-[var(--sl-ink-muted)]">
                {t('overview.readiness')}
              </div>
              <div
                data-testid="readyz-status"
                className="text-lg font-mono font-semibold flex items-center gap-2"
              >
                {readyQuery.isLoading ? (
                  <span className="text-[var(--sl-ink-subtle)]">…</span>
                ) : readyQuery.isError ? (
                  <>
                    <AlertTriangle className="w-4 h-4 text-[var(--sl-crimson)]" />
                    <span className="text-[var(--sl-crimson)]">
                      {t('common.statusUnavailable')}
                    </span>
                  </>
                ) : readyOk ? (
                  <>
                    <CheckCircle2 className="w-4 h-4 text-[var(--sl-emerald)]" />
                    <span className="text-[var(--sl-emerald)]">
                      {readyQuery.data?.status}
                    </span>
                  </>
                ) : (
                  <>
                    <AlertTriangle className="w-4 h-4 text-[var(--sl-amber)]" />
                    <span className="text-[var(--sl-amber)]">
                      {readyQuery.data?.status ?? 'not_ready'}
                    </span>
                  </>
                )}
              </div>
              {readyQuery.data && !readyOk && (
                <div className="flex items-center gap-3 text-[11px] font-mono text-[var(--sl-ink-muted)]">
                  <span>
                    {t('overview.metaDb')}: {String(Boolean(readyQuery.data.meta_db))}
                  </span>
                  <span>
                    {t('overview.irCache')}: {String(Boolean(readyQuery.data.ir_cache))}
                  </span>
                </div>
              )}
            </div>
            <span
              className={`px-2 py-1 rounded font-mono text-[11px] font-semibold shrink-0 ${
                readyOk
                  ? 'bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)]'
                  : 'bg-[var(--sl-amber-soft)] text-[var(--sl-amber)]'
              }`}
            >
              {readyOk ? t('common.statusReady') : t('common.statusDegraded')}
            </span>
          </div>
        </div>
      </section>

      {/* Tenant Assets & Audit Counters (Admin) or Scoped Notice (Analyst) */}
      <section className="space-y-3">
        <div className="flex items-center gap-2 text-xs font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
          <Activity className="w-3.5 h-3.5" />
          <span>{t('overview.assetsTitle')}</span>
        </div>

        {isAdmin ? (
          <div className="space-y-4">
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-4">
              <div className="sl-card rounded-lg p-4 space-y-1">
                <div className="flex items-center justify-between text-xs text-[var(--sl-ink-muted)]">
                  <span>{t('overview.datasourcesCount')}</span>
                  <Database className="w-4 h-4 text-[var(--sl-accent)]" />
                </div>
                <div
                  data-testid="metric-datasources-count"
                  className="text-2xl font-mono font-bold tabular-nums"
                >
                  {datasourcesQuery.isLoading
                    ? '…'
                    : (datasourcesQuery.data?.length ?? 0)}
                </div>
              </div>

              <div className="sl-card rounded-lg p-4 space-y-1">
                <div className="flex items-center justify-between text-xs text-[var(--sl-ink-muted)]">
                  <span>{t('overview.domainsCount')}</span>
                  <FileCode2 className="w-4 h-4 text-[var(--sl-accent)]" />
                </div>
                <div className="flex items-baseline gap-2">
                  <span
                    data-testid="metric-domains-count"
                    className="text-2xl font-mono font-bold tabular-nums"
                  >
                    {modelsQuery.isLoading ? '…' : (modelsQuery.data?.length ?? 0)}
                  </span>
                  {modelsQuery.data && (
                    <span className="text-xs font-mono text-[var(--sl-ink-subtle)]">
                      ({publishedDomainsCount} {t('overview.publishedDomains')})
                    </span>
                  )}
                </div>
              </div>

              <div className="sl-card rounded-lg p-4 space-y-1">
                <div className="flex items-center justify-between text-xs text-[var(--sl-ink-muted)]">
                  <span>{t('overview.auditCount')}</span>
                  <ScrollText className="w-4 h-4 text-[var(--sl-accent)]" />
                </div>
                <div
                  data-testid="metric-audit-count"
                  className="text-2xl font-mono font-bold tabular-nums"
                >
                  {auditQuery.isLoading ? '…' : (auditQuery.data?.total ?? 0)}
                </div>
              </div>
            </div>

            {/* Recent Audit Summary */}
            <div className="sl-card rounded-lg overflow-hidden">
              <div className="px-4 py-3 border-b border-[var(--sl-border)] flex items-center justify-between">
                <span className="text-xs font-semibold uppercase tracking-wider text-[var(--sl-ink-muted)]">
                  {t('overview.recentAudits')}
                </span>
                <Link
                  to="/audit"
                  className="inline-flex items-center gap-1 text-xs font-mono text-[var(--sl-accent)] hover:underline"
                >
                  <span>{t('nav.audit')}</span>
                  <ArrowUpRight className="w-3.5 h-3.5" />
                </Link>
              </div>
              {auditQuery.data && auditQuery.data.items.length > 0 ? (
                <ul className="divide-y divide-[var(--sl-border)]">
                  {auditQuery.data.items.map((item) => (
                    <li
                      key={item.query_id}
                      className="px-4 py-2.5 flex items-center justify-between gap-3 text-xs font-mono"
                    >
                      <div className="flex items-center gap-2.5 min-w-0">
                        <span
                          className={`px-1.5 py-0.5 rounded text-[10px] font-semibold ${
                            item.status === 'success'
                              ? 'bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)]'
                              : 'bg-[var(--sl-amber-soft)] text-[var(--sl-amber)]'
                          }`}
                        >
                          {item.status}
                        </span>
                        <span className="truncate text-[var(--sl-ink)]">
                          {item.domain_name ?? '—'} · {item.tool_name}
                        </span>
                      </div>
                      <div className="flex items-center gap-3 shrink-0 text-[var(--sl-ink-subtle)]">
                        <span>{item.user_id}</span>
                        <span>{item.exec_ms != null ? `${item.exec_ms}ms` : '—'}</span>
                      </div>
                    </li>
                  ))}
                </ul>
              ) : (
                <div className="px-4 py-5 text-xs text-[var(--sl-ink-subtle)] font-mono">
                  {t('overview.noAudits')}
                </div>
              )}
            </div>
          </div>
        ) : (
          <div className="sl-card rounded-lg p-4 flex items-start gap-3">
            <Lock className="w-4 h-4 text-[var(--sl-amber)] shrink-0 mt-0.5" />
            <div>
              <div className="text-sm font-semibold">{t('overview.nonAdminNoticeTitle')}</div>
              <p className="mt-0.5 text-xs text-[var(--sl-ink-muted)]">
                {t('overview.nonAdminNoticeDesc')}
              </p>
            </div>
          </div>
        )}
      </section>

      {/* Flow A Workflow Stepper */}
      <section className="space-y-3">
        <div>
          <h3 className="text-sm font-semibold tracking-tight">{t('overview.flowTitle')}</h3>
          <p className="text-xs text-[var(--sl-ink-muted)]">{t('overview.flowSubtitle')}</p>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
          {FLOW_A_STEPS.map((step) => {
            const Icon = step.icon;
            const accessible = !step.adminOnly || isAdmin;

            if (!accessible) {
              return (
                <div
                  key={step.step}
                  className="sl-card rounded-lg p-4 opacity-65 flex flex-col justify-between gap-4"
                >
                  <div className="space-y-2">
                    <div className="flex items-center justify-between">
                      <Icon className="w-4 h-4 text-[var(--sl-ink-subtle)]" />
                      <span className="font-mono text-[10px] px-1.5 py-0.5 rounded border border-[var(--sl-border)] text-[var(--sl-ink-subtle)]">
                        {t('overview.restrictedStep')}
                      </span>
                    </div>
                    <div className="text-sm font-semibold">{t(step.titleKey)}</div>
                    <p className="text-xs text-[var(--sl-ink-muted)] leading-relaxed">
                      {t(step.descKey)}
                    </p>
                  </div>
                </div>
              );
            }

            return (
              <Link
                key={step.step}
                to={step.to}
                className="group sl-card rounded-lg p-4 hover:border-[var(--sl-accent)] transition-colors flex flex-col justify-between gap-4"
              >
                <div className="space-y-2">
                  <div className="flex items-center justify-between">
                    <div className="w-7 h-7 rounded border border-[var(--sl-border)] bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] flex items-center justify-center">
                      <Icon className="w-3.5 h-3.5" />
                    </div>
                    <span className="font-mono text-xs text-[var(--sl-ink-subtle)] group-hover:text-[var(--sl-accent)] inline-flex items-center gap-1">
                      <span>{t('overview.enterStep')}</span>
                      <ArrowUpRight className="w-3.5 h-3.5" />
                    </span>
                  </div>
                  <div className="text-sm font-semibold">{t(step.titleKey)}</div>
                  <p className="text-xs text-[var(--sl-ink-muted)] leading-relaxed">
                    {t(step.descKey)}
                  </p>
                </div>
              </Link>
            );
          })}
        </div>
      </section>
    </div>
  );
}
