import { Calculator, ChevronDown, ChevronRight, Key, Layers, RefreshCw, Sparkles, Table2, X } from 'lucide-react';
import { useEffect, useMemo, useState } from 'react';
import {
  useCrawlDatasourceMutation,
  useDatasourcesQuery,
  useDatasourceSnapshotsQuery,
} from '../../lib/adminApi';
import { ApiError, type StoredTableSnapshot } from '../../lib/api';
import { useI18n } from '../../lib/i18n';
import {
  buildScaffoldPreviewSummary,
  scaffoldEntityYaml,
} from '../../lib/yamlParser';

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
    entityName: string;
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
  const [mode, setMode] = useState<'replace' | 'merge'>('merge');
  const [schemasInput, setSchemasInput] = useState<string>('public');
  const [showYamlPreview, setShowYamlPreview] = useState<boolean>(false);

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

  const visualPreview = useMemo(() => {
    if (!activeSnapshot) return null;
    const safeEntity = entityName.trim() || activeSnapshot.table_name;
    return buildScaffoldPreviewSummary(activeSnapshot, safeEntity);
  }, [activeSnapshot, entityName]);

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
    if (!selectedDatasource || !generatedYaml || !activeSnapshot) return;
    onApplyYaml({
      yaml: generatedYaml,
      mode,
      targetFilePath: targetFilePath.trim() || 'domain.yaml',
      datasourceName: selectedDatasource.name,
      datasourceId: selectedDatasource.id,
      entityName: entityName.trim() || activeSnapshot.table_name,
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
              <span>{t('models.scaffold.eyebrow')}</span>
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

                  {activeSnapshot && visualPreview && (
                    <div data-testid="scaffold-visual-preview" className="space-y-2.5">
                      <div className="flex items-center justify-between text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
                        <span className="inline-flex items-center gap-1">
                          <Table2 className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
                          <span>{t('models.scaffold.visualPreviewHeading')}</span>
                        </span>
                        <span>{visualPreview.physicalTable}</span>
                      </div>

                      <div className="rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] p-3 space-y-2.5 text-xs">
                        <div className="flex flex-wrap items-center gap-2 font-mono text-[11px]">
                          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] border border-[var(--sl-amber)]/30">
                            <Key className="w-3 h-3" />
                            <span>
                              {t('models.inspectorPrimaryKey')}: {visualPreview.primaryKey}
                            </span>
                          </span>
                          {visualPreview.defaultTimeDimension && (
                            <span className="px-2 py-0.5 rounded bg-[var(--sl-surface)] border border-[var(--sl-border)] text-[var(--sl-ink-muted)]">
                              {t('models.inspectorDefaultTime')}: {visualPreview.defaultTimeDimension}
                            </span>
                          )}
                          {visualPreview.partitionColumn && (
                            <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] border border-[var(--sl-amber)]/30">
                              <Layers className="w-3 h-3" />
                              <span>
                                {t('models.badgePartition')}: {visualPreview.partitionColumn}
                              </span>
                            </span>
                          )}
                        </div>

                        <div className="space-y-1">
                          <div className="text-[10px] font-mono uppercase text-[var(--sl-ink-subtle)]">
                            {t('models.inspectorDimensions')} ({visualPreview.dimensions.length})
                          </div>
                          <div className="flex flex-wrap gap-1.5 font-mono text-[11px]">
                            {visualPreview.dimensions.map((d) => (
                              <span
                                key={d.name}
                                className="px-2 py-0.5 rounded border border-[var(--sl-border)] bg-[var(--sl-surface)] text-[var(--sl-ink)]"
                              >
                                {d.name} <span className="text-[10px] text-[var(--sl-ink-subtle)]">:{d.type}</span>
                              </span>
                            ))}
                          </div>
                        </div>

                        {visualPreview.measures.length > 0 && (
                          <div className="space-y-1">
                            <div className="text-[10px] font-mono uppercase text-[var(--sl-ink-subtle)]">
                              {t('models.inspectorMeasures')} ({visualPreview.measures.length})
                            </div>
                            <div className="flex flex-wrap gap-1.5 font-mono text-[11px]">
                              {visualPreview.measures.map((m) => (
                                <span
                                  key={m.name}
                                  className="px-2 py-0.5 rounded border border-[var(--sl-emerald)]/30 bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)]"
                                >
                                  {m.name} <span className="text-[10px] opacity-80">:{m.type}</span>
                                </span>
                              ))}
                            </div>
                          </div>
                        )}

                        <div className="space-y-1">
                          <div className="text-[10px] font-mono uppercase text-[var(--sl-ink-subtle)]">
                            {t('models.scaffold.starterMetrics')} ({visualPreview.starterMetrics.length})
                          </div>
                          <div className="flex flex-wrap gap-1.5 font-mono text-[11px]">
                            {visualPreview.starterMetrics.map((sm) => (
                              <span
                                key={sm.name}
                                className="inline-flex items-center gap-1 px-2 py-0.5 rounded border border-[var(--sl-accent)]/30 bg-[var(--sl-accent-soft)] text-[var(--sl-accent)]"
                              >
                                <Calculator className="w-3 h-3" />
                                <span>
                                  {sm.name} = {sm.expression}
                                </span>
                              </span>
                            ))}
                          </div>
                        </div>
                      </div>

                      {/* Optional Collapsed Raw YAML Preview */}
                      <div>
                        <button
                          type="button"
                          onClick={() => setShowYamlPreview((prev) => !prev)}
                          className="inline-flex items-center gap-1 text-[11px] font-mono text-[var(--sl-ink-subtle)] hover:text-[var(--sl-accent)]"
                        >
                          {showYamlPreview ? (
                            <ChevronDown className="w-3.5 h-3.5" />
                          ) : (
                            <ChevronRight className="w-3.5 h-3.5" />
                          )}
                          <span>{t('models.scaffold.previewHeading')}</span>
                        </button>
                        {showYamlPreview && (
                          <pre
                            data-testid="scaffold-yaml-preview"
                            className="mt-1.5 max-h-44 overflow-auto rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] p-3 font-mono text-[11px] leading-relaxed text-[var(--sl-ink)]"
                          >
                            {generatedYaml}
                          </pre>
                        )}
                      </div>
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
