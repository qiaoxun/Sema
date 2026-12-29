import {
  AlertCircle,
  AlertTriangle,
  CheckCircle2,
  Database,
  FolderSearch,
  Pencil,
  PlugZap,
  Plus,
  RefreshCw,
  ShieldCheck,
  Trash2,
  X,
} from 'lucide-react';
import { useState } from 'react';
import { DatasourceFormDialog } from '../components/datasources/DatasourceFormDialog';
import { SchemaExplorerDrawer } from '../components/datasources/SchemaExplorerDrawer';
import {
  getDatasourceDrift,
  useDatasourcesQuery,
  useDeleteDatasourceMutation,
  useTestDatasourceMutation,
  type DriftReport,
} from '../lib/adminApi';
import { ApiError, type ConnectionTestResponse, type DatasourcePublic } from '../lib/api';
import { useI18n } from '../lib/i18n';

interface RowTestState {
  status: 'testing' | 'success' | 'error';
  result?: ConnectionTestResponse;
  errorCode?: string;
  errorMessage?: string;
  traceId?: string | null;
}

function formatLatency(latencyMs: number): string {
  return Number.isInteger(latencyMs) ? `${latencyMs} ms` : `${latencyMs.toFixed(1)} ms`;
}

function formatTimestamp(iso: string): string {
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) {
    return iso;
  }
  return parsed.toISOString().replace('T', ' ').slice(0, 19) + 'Z';
}

function dialectBadgeClass(dialect: string): string {
  switch (dialect) {
    case 'postgresql':
      return 'bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] border-[var(--sl-accent)]/30';
    case 'mysql':
      return 'bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] border-[var(--sl-amber)]/30';
    case 'doris':
      return 'bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)] border-[var(--sl-emerald)]/30';
    default:
      return 'bg-[var(--sl-bg)] text-[var(--sl-ink-muted)] border-[var(--sl-border-strong)]';
  }
}

export function DataSourcesPage() {
  const { t } = useI18n();
  const datasourcesQuery = useDatasourcesQuery();
  const testMutation = useTestDatasourceMutation();
  const deleteMutation = useDeleteDatasourceMutation();

  const [formOpen, setFormOpen] = useState(false);
  const [editingDatasource, setEditingDatasource] = useState<DatasourcePublic | null>(null);
  const [explorerDatasource, setExplorerDatasource] = useState<DatasourcePublic | null>(null);
  const [deletingDatasource, setDeletingDatasource] = useState<DatasourcePublic | null>(null);
  const [testStates, setTestStates] = useState<Record<string, RowTestState>>({});
  const [driftDialog, setDriftDialog] = useState<{
    datasource: DatasourcePublic;
    report: DriftReport | null;
    loading: boolean;
    error: string | null;
  } | null>(null);

  async function handleCheckDrift(ds: DatasourcePublic) {
    setDriftDialog({ datasource: ds, report: null, loading: true, error: null });
    try {
      const report = await getDatasourceDrift(ds.id);
      setDriftDialog({ datasource: ds, report, loading: false, error: null });
    } catch (err) {
      setDriftDialog({
        datasource: ds,
        report: null,
        loading: false,
        error: err instanceof Error ? err.message : 'Drift check failed',
      });
    }
  }

  function handleOpenCreate() {
    setEditingDatasource(null);
    setFormOpen(true);
  }

  function handleOpenEdit(ds: DatasourcePublic) {
    setEditingDatasource(ds);
    setFormOpen(true);
  }

  async function handleTestConnection(ds: DatasourcePublic) {
    setTestStates((prev) => ({
      ...prev,
      [ds.id]: { status: 'testing' },
    }));

    try {
      const result = await testMutation.mutateAsync(ds.id);
      if (!result.ok || !result.read_only) {
        setTestStates((prev) => ({
          ...prev,
          [ds.id]: {
            status: 'error',
            result,
            errorCode: !result.read_only
              ? 'WAREHOUSE_READONLY_VIOLATION'
              : 'WAREHOUSE_CONNECTION_ERROR',
            errorMessage: result.error ?? t('datasources.readOnlyViolation'),
          },
        }));
        return;
      }

      setTestStates((prev) => ({
        ...prev,
        [ds.id]: {
          status: 'success',
          result,
        },
      }));
    } catch (err) {
      if (err instanceof ApiError) {
        setTestStates((prev) => ({
          ...prev,
          [ds.id]: {
            status: 'error',
            errorCode: err.errorCode,
            errorMessage: err.message,
            traceId: err.traceId,
          },
        }));
      } else {
        setTestStates((prev) => ({
          ...prev,
          [ds.id]: {
            status: 'error',
            errorCode: 'WAREHOUSE_CONNECTION_ERROR',
            errorMessage: err instanceof Error ? err.message : t('datasources.testFailed'),
          },
        }));
      }
    }
  }

  async function handleConfirmDelete() {
    if (!deletingDatasource) return;
    const targetId = deletingDatasource.id;
    try {
      await deleteMutation.mutateAsync(targetId);
      setTestStates((prev) => {
        const next = { ...prev };
        delete next[targetId];
        return next;
      });
      if (explorerDatasource?.id === targetId) {
        setExplorerDatasource(null);
      }
      setDeletingDatasource(null);
    } catch {
      // Error displayed in delete dialog
    }
  }

  const datasources = datasourcesQuery.data ?? [];

  return (
    <div className="space-y-5">
      {/* Page Header */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
        <div>
          <h2 className="text-xl font-bold tracking-tight">{t('datasources.title')}</h2>
          <p className="mt-1 text-sm text-[var(--sl-ink-muted)]">
            {t('datasources.subtitle')}
          </p>
        </div>

        <div className="flex items-center gap-2 self-start sm:self-auto">
          <button
            type="button"
            onClick={() => void datasourcesQuery.refetch()}
            className="inline-flex items-center gap-1.5 px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] hover:border-[var(--sl-accent)] text-xs font-medium text-[var(--sl-ink)] transition-colors"
          >
            <RefreshCw className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
            <span>{t('common.refresh')}</span>
          </button>
          <button
            type="button"
            onClick={handleOpenCreate}
            className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-md bg-[var(--sl-accent)] hover:bg-[var(--sl-accent-hover)] text-white dark:text-[#0C1014] text-xs font-semibold transition-colors"
          >
            <Plus className="w-3.5 h-3.5" />
            <span>{t('datasources.newButton')}</span>
          </button>
        </div>
      </div>

      {/* Load Error */}
      {datasourcesQuery.error && (
        <div
          role="alert"
          className="flex items-start gap-2.5 p-3.5 rounded-lg border border-[var(--sl-crimson)]/40 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] text-xs font-mono"
        >
          <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
          <div>
            <div className="font-semibold">{t('datasources.loadError')}</div>
            <div>
              {datasourcesQuery.error instanceof ApiError
                ? `${datasourcesQuery.error.errorCode}: ${datasourcesQuery.error.message}`
                : datasourcesQuery.error.message}
            </div>
          </div>
        </div>
      )}

      {/* Content */}
      {datasourcesQuery.isLoading ? (
        <div className="sl-card rounded-lg p-8 text-center text-xs font-mono text-[var(--sl-ink-subtle)]">
          {t('datasources.loading')}
        </div>
      ) : datasources.length === 0 ? (
        <div className="sl-card rounded-lg p-10 text-center space-y-3">
          <div className="w-10 h-10 rounded-lg border border-[var(--sl-border-strong)] bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] flex items-center justify-center mx-auto">
            <Database className="w-5 h-5" />
          </div>
          <div className="text-sm font-semibold">{t('datasources.emptyTitle')}</div>
          <p className="text-xs text-[var(--sl-ink-muted)] max-w-md mx-auto">
            {t('datasources.emptyDesc')}
          </p>
        </div>
      ) : (
        <div className="space-y-3">
          {datasources.map((ds) => {
            const testState = testStates[ds.id];
            const isTesting = testState?.status === 'testing';

            return (
              <article
                key={ds.id}
                data-testid={`datasource-row-${ds.id}`}
                className="sl-card rounded-lg p-4 space-y-3"
              >
                <div className="flex flex-col lg:flex-row lg:items-center lg:justify-between gap-3">
                  {/* Primary Metadata */}
                  <div className="space-y-1.5 min-w-0">
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="text-sm font-bold font-mono text-[var(--sl-ink)]">
                        {ds.name}
                      </span>
                      <span
                        className={`text-[10px] font-mono font-semibold uppercase px-1.5 py-0.5 rounded border ${dialectBadgeClass(ds.dialect)}`}
                      >
                        {ds.dialect}
                      </span>
                      <span className="text-[10px] font-mono px-1.5 py-0.5 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)] text-[var(--sl-ink-muted)]">
                        {ds.tenant_id ?? t('datasources.globalTenant')}
                      </span>
                      <span className="inline-flex items-center gap-1 text-[10px] font-mono text-[var(--sl-emerald)]">
                        <ShieldCheck className="w-3 h-3" />
                        <span>{t('datasources.credentialsSealed')}</span>
                      </span>
                    </div>

                    <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs font-mono text-[var(--sl-ink-muted)] tabular-nums">
                      <span>
                        {ds.host}:{ds.port}/{ds.database_name}
                      </span>
                      <span>
                        {t('datasources.colUser')}: <strong className="text-[var(--sl-ink)]">{ds.username}</strong>
                      </span>
                      <span>
                        {t('datasources.sslLabel')}: {ds.ssl_mode}
                      </span>
                      <span>
                        {t('datasources.maxRowsLabel')}: {ds.max_limit_rows}
                      </span>
                      <span>
                        {t('datasources.timeoutLabel')}: {ds.query_timeout_sec}s
                      </span>
                      <span className="text-[var(--sl-ink-subtle)]">
                        {t('datasources.colUpdated')}: {formatTimestamp(ds.updated_at)}
                      </span>
                    </div>
                  </div>

                  {/* Action Buttons */}
                  <div className="flex flex-wrap items-center gap-2 shrink-0">
                    <button
                      type="button"
                      onClick={() => void handleTestConnection(ds)}
                      disabled={isTesting}
                      className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] text-xs font-medium text-[var(--sl-ink)] transition-colors disabled:opacity-60"
                    >
                      <PlugZap className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
                      <span>
                        {isTesting ? t('datasources.testingAction') : t('datasources.testAction')}
                      </span>
                    </button>

                    <button
                      type="button"
                      onClick={() => setExplorerDatasource(ds)}
                      className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md border border-[var(--sl-accent)]/40 bg-[var(--sl-accent-soft)] hover:bg-[var(--sl-accent)] hover:text-white dark:hover:text-[#0C1014] text-xs font-medium text-[var(--sl-accent)] transition-colors"
                    >
                      <FolderSearch className="w-3.5 h-3.5" />
                      <span>{t('datasources.exploreAction')}</span>
                    </button>

                    <button
                      type="button"
                      onClick={() => void handleCheckDrift(ds)}
                      className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-amber)] text-xs font-medium text-[var(--sl-ink)] transition-colors"
                    >
                      <AlertTriangle className="w-3.5 h-3.5 text-[var(--sl-amber)]" />
                      <span>Drift</span>
                    </button>

                    <button
                      type="button"
                      onClick={() => handleOpenEdit(ds)}
                      className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-ink-muted)] text-xs font-medium text-[var(--sl-ink)] transition-colors"
                    >
                      <Pencil className="w-3.5 h-3.5" />
                      <span>{t('datasources.editAction')}</span>
                    </button>

                    <button
                      type="button"
                      onClick={() => {
                        deleteMutation.reset();
                        setDeletingDatasource(ds);
                      }}
                      className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-crimson)]/50 hover:text-[var(--sl-crimson)] text-xs font-medium text-[var(--sl-ink-muted)] transition-colors"
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                      <span>{t('datasources.deleteAction')}</span>
                    </button>
                  </div>
                </div>

                {/* Inline Connection Test Feedback */}
                {testState?.status === 'success' && testState.result && (
                  <div
                    data-testid={`test-success-${ds.id}`}
                    className="flex flex-wrap items-center gap-2.5 px-3 py-2 rounded-md border border-[var(--sl-emerald)]/30 bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)] text-xs font-mono"
                  >
                    <CheckCircle2 className="w-4 h-4 shrink-0" />
                    <span className="font-semibold">
                      {t('datasources.readOnlyVerified')}
                    </span>
                    <span className="tabular-nums">
                      {formatLatency(testState.result.latency_ms)}
                    </span>
                    {testState.result.grants.length > 0 && (
                      <span>
                        {t('datasources.grantsLabel')}: [{testState.result.grants.join(', ')}]
                      </span>
                    )}
                  </div>
                )}

                {testState?.status === 'error' && (
                  <div
                    role="alert"
                    data-testid={`test-error-${ds.id}`}
                    className="flex items-start gap-2.5 px-3 py-2 rounded-md border border-[var(--sl-crimson)]/40 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] text-xs font-mono"
                  >
                    <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
                    <div className="min-w-0 space-y-0.5">
                      <div className="font-semibold break-words">
                        {testState.errorCode}: {testState.errorMessage}
                      </div>
                      {testState.traceId && (
                        <div className="text-[10px] opacity-80">
                          {t('common.trace')}: {testState.traceId}
                        </div>
                      )}
                    </div>
                  </div>
                )}
              </article>
            );
          })}
        </div>
      )}

      {/* Create / Edit Modal */}
      <DatasourceFormDialog
        open={formOpen}
        editingDatasource={editingDatasource}
        onClose={() => setFormOpen(false)}
      />

      {/* Schema Explorer Drawer */}
      <SchemaExplorerDrawer
        open={explorerDatasource !== null}
        datasource={explorerDatasource}
        onClose={() => setExplorerDatasource(null)}
      />

      {/* Delete Confirmation Dialog */}
      {deletingDatasource && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 backdrop-blur-[1px] p-4"
          onClick={(e) => {
            if (e.target === e.currentTarget && !deleteMutation.isPending) {
              setDeletingDatasource(null);
            }
          }}
        >
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby="delete-datasource-title"
            className="w-full max-w-md rounded-lg border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] p-5 shadow-xl space-y-4"
          >
            <div className="flex items-start gap-3">
              <div className="w-8 h-8 rounded-md bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] flex items-center justify-center shrink-0">
                <Trash2 className="w-4 h-4" />
              </div>
              <div className="space-y-1">
                <h3 id="delete-datasource-title" className="text-sm font-bold">
                  {t('datasources.deleteConfirmTitle')}
                </h3>
                <p className="text-xs text-[var(--sl-ink-muted)]">
                  {t('datasources.deleteConfirmDesc')}{' '}
                  <strong className="font-mono text-[var(--sl-ink)]">
                    {deletingDatasource.name}
                  </strong>
                </p>
              </div>
            </div>

            {deleteMutation.error && (
              <div
                role="alert"
                className="p-2.5 rounded-md border border-[var(--sl-crimson)]/40 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] text-xs font-mono"
              >
                {deleteMutation.error instanceof ApiError
                  ? `${deleteMutation.error.errorCode}: ${deleteMutation.error.message}`
                  : deleteMutation.error.message}
              </div>
            )}

            <div className="flex items-center justify-end gap-2">
              <button
                type="button"
                onClick={() => setDeletingDatasource(null)}
                disabled={deleteMutation.isPending}
                className="px-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-medium text-[var(--sl-ink)] disabled:opacity-60"
              >
                {t('common.cancel')}
              </button>
              <button
                type="button"
                onClick={() => void handleConfirmDelete()}
                disabled={deleteMutation.isPending}
                className="px-3.5 py-1.5 rounded-md bg-[var(--sl-crimson)] hover:opacity-90 text-white text-xs font-semibold disabled:opacity-60"
              >
                {deleteMutation.isPending
                  ? t('datasources.deleting')
                  : t('common.confirm')}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Schema Drift Modal */}
      {driftDialog && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/45 p-4 backdrop-blur-[1px]"
          onClick={(e) => {
            if (e.target === e.currentTarget) setDriftDialog(null);
          }}
        >
          <div
            role="dialog"
            aria-modal="true"
            className="w-full max-w-2xl max-h-[80vh] flex flex-col rounded-lg border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] shadow-2xl overflow-hidden"
          >
            <div className="px-5 py-3.5 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex items-center justify-between">
              <div>
                <div className="text-[11px] font-mono uppercase tracking-wider text-[var(--sl-amber)]">
                  Schema Drift
                </div>
                <h3 className="text-base font-bold font-mono">{driftDialog.datasource.name}</h3>
              </div>
              <button
                type="button"
                onClick={() => setDriftDialog(null)}
                aria-label={t('common.close')}
                className="p-1.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] text-[var(--sl-ink-muted)]"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <div className="flex-1 overflow-y-auto p-4 space-y-3 text-xs font-mono">
              {driftDialog.loading ? (
                <div className="text-[var(--sl-ink-subtle)]">Checking snapshots against published models…</div>
              ) : driftDialog.error ? (
                <div className="p-3 rounded border border-[var(--sl-crimson)]/40 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)]">
                  {driftDialog.error}
                </div>
              ) : driftDialog.report ? (
                <>
                  <div className="flex flex-wrap gap-3">
                    <span className="text-[var(--sl-crimson)]">Breaking: {driftDialog.report.breaking_count}</span>
                    <span className="text-[var(--sl-amber)]">Warnings: {driftDialog.report.warning_count}</span>
                    <span className="text-[var(--sl-ink-muted)]">Info: {driftDialog.report.info_count}</span>
                  </div>
                  {driftDialog.report.findings.length === 0 ? (
                    <div className="text-[var(--sl-emerald)]">No schema drift detected.</div>
                  ) : (
                    driftDialog.report.findings.map((f, idx) => (
                      <div
                        key={idx}
                        className="rounded border border-[var(--sl-border)] bg-[var(--sl-bg)] p-2.5 space-y-1"
                      >
                        <div className="font-semibold">
                          [{f.severity.toUpperCase()}] {f.domain}.{f.entity}
                          {f.column ? `.${f.column}` : ''} ({f.kind})
                        </div>
                        <div className="text-[var(--sl-ink-muted)]">{f.message}</div>
                        {f.impacted_assets.length > 0 && (
                          <div className="text-[10px] text-[var(--sl-ink-subtle)]">
                            Impacted: {f.impacted_assets.join(', ')}
                          </div>
                        )}
                      </div>
                    ))
                  )}
                </>
              ) : null}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
