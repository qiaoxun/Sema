import { RefreshCw, Sparkles, Table2, X } from 'lucide-react';
import { useEffect, useMemo, useState } from 'react';
import {
  useCrawlDatasourceMutation,
  useDatasourcesQuery,
  useDatasourceSnapshotsQuery,
} from '../../lib/adminApi';
import { ApiError, type StoredTableSnapshot } from '../../lib/api';
import { useI18n } from '../../lib/i18n';
import { scaffoldEntityYaml } from '../../lib/yamlParser';

interface ScaffoldFromTableModalProps {
  open: boolean;
  onClose: () => void;
  initialDatasourceId?: string | null;
  currentDomain: string;
  activeFilePath: string;
  onApplyYaml: (params: {
    yaml: string;
    mode: 'replace' | 'merge';
    targetFilePath: string;
    datasourceName: string;
    datasourceId: string;
  }) => void;
}

function tableKey(snap: StoredTableSnapshot): string {
  return `${snap.schema_name}.${snap.table_name}`;
}

export function ScaffoldFromTableModal({
  open,
  onClose,
  initialDatasourceId,
  currentDomain,
  activeFilePath,
  onApplyYaml,
}: ScaffoldFromTableModalProps) {
  const { t } = useI18n();
  const datasourcesQuery = useDatasourcesQuery({ enabled: open });
  const datasources = datasourcesQuery.data ?? [];

  const [selectedDsId, setSelectedDsId] = useState<string>('');
  const [selectedTableKey, setSelectedTableKey] = useState<string>('');
  const [entityName, setEntityName] = useState<string>('');
  const [targetFilePath, setTargetFilePath] = useState<string>(activeFilePath || 'domain.yaml');
  const [mode, setMode] = useState<'replace' | 'merge'>('replace');
  const [schemasInput, setSchemasInput] = useState<string>('public');

  const crawlMutation = useCrawlDatasourceMutation();

  // Initialize datasource selection when modal opens or initialDatasourceId/datasources arrive
  useEffect(() => {
    if (!open) return;
    setTargetFilePath(activeFilePath || 'domain.yaml');
    if (datasources.length === 0) {
      setSelectedDsId('');
      return;
    }
    const preferred =
      initialDatasourceId && datasources.some((d) => d.id === initialDatasourceId)
        ? initialDatasourceId
        : datasources.some((d) => d.id === selectedDsId)
          ? selectedDsId
          : datasources[0].id;
    setSelectedDsId(preferred);
  }, [open, initialDatasourceId, datasources, activeFilePath, selectedDsId]);

  const selectedDatasource = useMemo(
    () => datasources.find((d) => d.id === selectedDsId) ?? null,
    [datasources, selectedDsId],
  );

  useEffect(() => {
    if (!selectedDatasource) return;
    setSchemasInput(
      selectedDatasource.dialect === 'postgresql'
        ? 'public'
        : selectedDatasource.database_name,
    );
  }, [selectedDatasource]);

  const snapshotsQuery = useDatasourceSnapshotsQuery(
    open && selectedDsId ? selectedDsId : null,
  );
  const snapshots = snapshotsQuery.data ?? [];

  // Auto-select first snapshot when datasource snapshots load
  useEffect(() => {
    if (!open) return;
    if (snapshots.length === 0) {
      setSelectedTableKey('');
      setEntityName('');
      return;
    }
    const matched = snapshots.find((s) => tableKey(s) === selectedTableKey);
    const chosen = matched ?? snapshots[0];
    const nextKey = tableKey(chosen);
    if (nextKey !== selectedTableKey) {
      setSelectedTableKey(nextKey);
      setEntityName(chosen.table_name);
    }
  }, [open, snapshots, selectedTableKey]);

  const activeSnapshot = useMemo(
    () => snapshots.find((s) => tableKey(s) === selectedTableKey) ?? null,
    [snapshots, selectedTableKey],
  );

  const generatedYaml = useMemo(() => {
    if (!activeSnapshot || !selectedDatasource) return '';
    const safeDomain = currentDomain.trim() || 'new_domain';
    const safeEntity = entityName.trim() || activeSnapshot.table_name;
    return scaffoldEntityYaml({
      domain: safeDomain,
      datasourceName: selectedDatasource.name,
      snapshot: activeSnapshot,
      entityName: safeEntity,
    });
  }, [activeSnapshot, selectedDatasource, currentDomain, entityName]);

  useEffect(() => {
    if (!open) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === 'Escape') {
        onClose();
      }
    }
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [open, onClose]);

  if (!open) {
    return null;
  }

  async function handleCrawl() {
    if (!selectedDsId) return;
    const schemas = schemasInput
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean);
    if (schemas.length === 0) return;
    try {
      await crawlMutation.mutateAsync({ datasourceId: selectedDsId, schemas });
    } catch {
      // surfaced via crawlMutation.error
    }
  }

  function handleSelectTable(nextKey: string) {
    setSelectedTableKey(nextKey);
    const snap = snapshots.find((s) => tableKey(s) === nextKey);
    if (snap) {
      setEntityName(snap.table_name);
    }
  }

  function handleApply() {
    if (!selectedDatasource || !generatedYaml) return;
    onApplyYaml({
      yaml: generatedYaml,
      mode,
      targetFilePath: targetFilePath.trim() || 'domain.yaml',
      datasourceName: selectedDatasource.name,
      datasourceId: selectedDatasource.id,
    });
    onClose();
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4 backdrop-blur-[1px]"
      onClick={(e) => {
        if (e.target === e.currentTarget) {
          onClose();
        }
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="scaffold-modal-title"
        className="w-full max-w-3xl max-h-[90vh] flex flex-col rounded-lg border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] shadow-2xl overflow-hidden"
      >
        <div className="px-5 py-3.5 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex items-center justify-between gap-3">
          <div>
            <div className="flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-[var(--sl-accent)]">
              <Sparkles className="w-3.5 h-3.5" />
              <span>YAML SCAFFOLD</span>
            </div>
            <h3 id="scaffold-modal-title" className="text-base font-bold tracking-tight">
              {t('models.scaffold.title')}
            </h3>
            <p className="text-xs text-[var(--sl-ink-muted)] mt-0.5">
              {t('models.scaffold.subtitle')}
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label={t('common.close')}
            className="p-1.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] hover:border-[var(--sl-border-strong)] text-[var(--sl-ink-muted)]"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="p-5 overflow-y-auto space-y-4">
          {datasources.length === 0 ? (
            <div className="p-3 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] text-xs text-[var(--sl-ink-muted)]">
              {t('models.scaffold.noDatasources')}
            </div>
          ) : (
            <>
              {/* Datasource + Crawl trigger */}
              <div className="grid grid-cols-1 md:grid-cols-12 gap-3 items-end">
                <div className="md:col-span-6">
                  <label
                    htmlFor="scaffold-datasource-select"
                    className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
                  >
                    {t('models.scaffold.datasourceLabel')}
                  </label>
                  <select
                    id="scaffold-datasource-select"
                    value={selectedDsId}
                    onChange={(e) => {
                      setSelectedDsId(e.target.value);
                      setSelectedTableKey('');
                    }}
                    className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
                  >
                    {datasources.map((ds) => (
                      <option key={ds.id} value={ds.id}>
                        {ds.name} ({ds.dialect} · {ds.database_name})
                      </option>
                    ))}
                  </select>
                </div>

                <div className="md:col-span-4">
                  <label
                    htmlFor="scaffold-schemas-input"
                    className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
                  >
                    {t('explorer.schemasLabel')}
                  </label>
                  <input
                    id="scaffold-schemas-input"
                    type="text"
                    value={schemasInput}
                    onChange={(e) => setSchemasInput(e.target.value)}
                    placeholder={t('models.scaffold.schemasPlaceholder')}
                    className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
                  />
                </div>

                <div className="md:col-span-2">
                  <button
                    type="button"
                    onClick={() => void handleCrawl()}
                    disabled={crawlMutation.isPending || !selectedDsId}
                    className="w-full inline-flex items-center justify-center gap-1.5 px-3 py-2 rounded-md border border-[var(--sl-accent)] bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] text-xs font-semibold hover:bg-[var(--sl-accent)] hover:text-white dark:hover:text-[#0C1014] transition-colors disabled:opacity-50"
                  >
                    <RefreshCw
                      className={`w-3.5 h-3.5 ${crawlMutation.isPending ? 'animate-spin' : ''}`}
                    />
                    <span>
                      {crawlMutation.isPending
                        ? t('models.scaffold.crawlingButton')
                        : t('models.scaffold.crawlButton')}
                    </span>
                  </button>
                </div>
              </div>

              {crawlMutation.error && (
                <div
                  role="alert"
                  className="px-3 py-2 rounded-md border border-[var(--sl-crimson)]/35 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] text-xs font-mono"
                >
                  {crawlMutation.error instanceof ApiError
                    ? `${crawlMutation.error.errorCode}: ${crawlMutation.error.message}`
                    : crawlMutation.error.message}
                </div>
              )}

              {/* Table + Entity Name + Target File + Mode */}
              {snapshotsQuery.isLoading ? (
                <div className="text-xs font-mono text-[var(--sl-ink-subtle)]">
                  {t('explorer.loadingSnapshots')}
                </div>
              ) : snapshots.length === 0 ? (
                <div className="p-3 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] text-xs text-[var(--sl-ink-muted)]">
                  {t('models.scaffold.noSnapshots')}
                </div>
              ) : (
                <>
                  <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
                    <div>
                      <label
                        htmlFor="scaffold-table-select"
                        className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
                      >
                        {t('models.scaffold.tableLabel')}
                      </label>
                      <select
                        id="scaffold-table-select"
                        value={selectedTableKey}
                        onChange={(e) => handleSelectTable(e.target.value)}
                        className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
                      >
                        {snapshots.map((snap) => {
                          const key = tableKey(snap);
                          return (
                            <option key={key} value={key}>
                              {key} ({snap.columns_json.length} cols)
                            </option>
                          );
                        })}
                      </select>
                    </div>

                    <div>
                      <label
                        htmlFor="scaffold-entity-name"
                        className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
                      >
                        {t('models.scaffold.entityNameLabel')}
                      </label>
                      <input
                        id="scaffold-entity-name"
                        type="text"
                        value={entityName}
                        onChange={(e) => setEntityName(e.target.value)}
                        className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
                      />
                    </div>

                    <div>
                      <label
                        htmlFor="scaffold-target-file"
                        className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
                      >
                        {t('models.scaffold.targetFileLabel')}
                      </label>
                      <input
                        id="scaffold-target-file"
                        type="text"
                        value={targetFilePath}
                        onChange={(e) => setTargetFilePath(e.target.value)}
                        className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
                      />
                    </div>

                    <div>
                      <label
                        htmlFor="scaffold-write-mode"
                        className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
                      >
                        {t('models.scaffold.modeLabel')}
                      </label>
                      <select
                        id="scaffold-write-mode"
                        value={mode}
                        onChange={(e) => setMode(e.target.value as 'replace' | 'merge')}
                        className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
                      >
                        <option value="replace">{t('models.scaffold.modeReplace')}</option>
                        <option value="merge">{t('models.scaffold.modeInsert')}</option>
                      </select>
                    </div>
                  </div>

                  {activeSnapshot && (
                    <div className="space-y-1.5">
                      <div className="flex items-center justify-between text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
                        <span className="inline-flex items-center gap-1">
                          <Table2 className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
                          <span>{t('models.scaffold.previewHeading')}</span>
                        </span>
                        <span>
                          {activeSnapshot.schema_name}.{activeSnapshot.table_name}
                        </span>
                      </div>
                      <pre
                        data-testid="scaffold-yaml-preview"
                        className="max-h-56 overflow-auto rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] p-3 font-mono text-[11px] leading-relaxed text-[var(--sl-ink)]"
                      >
                        {generatedYaml}
                      </pre>
                    </div>
                  )}
                </>
              )}
            </>
          )}
        </div>

        <div className="px-5 py-3 border-t border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex items-center justify-end gap-2">
          <button
            type="button"
            onClick={onClose}
            className="px-3.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-medium text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]"
          >
            {t('common.cancel')}
          </button>
          <button
            type="button"
            onClick={handleApply}
            disabled={!generatedYaml}
            className="inline-flex items-center gap-1.5 px-4 py-1.5 rounded-md bg-[var(--sl-accent)] hover:bg-[var(--sl-accent-hover)] text-white dark:text-[#0C1014] text-xs font-semibold transition-colors disabled:opacity-50"
          >
            <Sparkles className="w-3.5 h-3.5" />
            <span>{t('models.scaffold.applyButton')}</span>
          </button>
        </div>
      </div>
    </div>
  );
}
