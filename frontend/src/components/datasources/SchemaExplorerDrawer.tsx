import {
  AlertCircle,
  ArrowUpRight,
  CheckCircle2,
  Database,
  Key,
  Layers,
  RefreshCw,
  Search,
  Table2,
  X,
} from 'lucide-react';
import { useEffect, useMemo, useState, type FormEvent } from 'react';
import { Link } from 'react-router-dom';
import {
  useCrawlDatasourceMutation,
  useDatasourceSnapshotsQuery,
  type CrawlDatasourceResponse,
} from '../../lib/adminApi';
import { ApiError, type DatasourcePublic, type StoredTableSnapshot } from '../../lib/api';
import { useI18n } from '../../lib/i18n';

interface SchemaExplorerDrawerProps {
  open: boolean;
  datasource: DatasourcePublic | null;
  onClose: () => void;
}

interface ParsedPartitionInfo {
  strategy: string;
  columns: string[];
}

function parsePartitionInfo(
  partitionInfo: Record<string, unknown> | null,
): ParsedPartitionInfo | null {
  if (!partitionInfo) return null;
  const rawType = partitionInfo.type;
  const strategy = typeof rawType === 'string' && rawType.trim()
    ? rawType.trim().toUpperCase()
    : null;
  if (!strategy) return null;

  const rawCols = partitionInfo.columns;
  const columns = Array.isArray(rawCols)
    ? rawCols.map((c) => String(c).trim()).filter(Boolean)
    : [];

  return { strategy, columns };
}

function partitionBadgeTone(strategy: string): string {
  switch (strategy) {
    case 'RANGE':
      return 'bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] border-[var(--sl-amber)]/30';
    case 'LIST':
      return 'bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] border-[var(--sl-accent)]/30';
    case 'HASH':
      return 'bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)] border-[var(--sl-emerald)]/30';
    default:
      return 'bg-[var(--sl-bg)] text-[var(--sl-ink-muted)] border-[var(--sl-border-strong)]';
  }
}

function tableKey(snap: StoredTableSnapshot): string {
  return `${snap.schema_name}.${snap.table_name}`;
}

export function SchemaExplorerDrawer({
  open,
  datasource,
  onClose,
}: SchemaExplorerDrawerProps) {
  const { t } = useI18n();
  const [schemasInput, setSchemasInput] = useState('public');
  const [searchQuery, setSearchQuery] = useState('');
  const [selectedTableKey, setSelectedTableKey] = useState<string | null>(null);
  const [crawlValidationError, setCrawlValidationError] = useState<string | null>(null);
  const [crawlResult, setCrawlResult] = useState<CrawlDatasourceResponse | null>(null);

  const datasourceId = open && datasource ? datasource.id : null;

  const snapshotsQuery = useDatasourceSnapshotsQuery(datasourceId);
  const crawlMutation = useCrawlDatasourceMutation();
  const { reset: resetCrawl } = crawlMutation;

  useEffect(() => {
    if (!open) return;
    setSearchQuery('');
    setSelectedTableKey(null);
    setCrawlValidationError(null);
    setCrawlResult(null);
    resetCrawl();
    setSchemasInput(datasource?.dialect === 'postgresql' ? 'public' : datasource?.database_name ?? '');
  }, [open, datasource?.id, datasource?.dialect, datasource?.database_name, resetCrawl]);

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

  const snapshots = snapshotsQuery.data ?? [];

  const filteredSnapshots = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return snapshots;
    return snapshots.filter(
      (snap) =>
        snap.schema_name.toLowerCase().includes(q) ||
        snap.table_name.toLowerCase().includes(q) ||
        `${snap.schema_name}.${snap.table_name}`.toLowerCase().includes(q),
    );
  }, [snapshots, searchQuery]);

  const activeTable = useMemo(() => {
    if (filteredSnapshots.length === 0) return null;
    if (selectedTableKey) {
      const matched = filteredSnapshots.find((s) => tableKey(s) === selectedTableKey);
      if (matched) return matched;
    }
    return filteredSnapshots[0];
  }, [filteredSnapshots, selectedTableKey]);

  if (!open || !datasource) {
    return null;
  }

  async function handleCrawlSubmit(e: FormEvent) {
    e.preventDefault();
    if (!datasource) return;
    setCrawlValidationError(null);
    setCrawlResult(null);

    const parsedSchemas = Array.from(
      new Set(
        schemasInput
          .split(',')
          .map((s) => s.trim())
          .filter(Boolean),
      ),
    );

    if (parsedSchemas.length === 0) {
      setCrawlValidationError(t('explorer.crawlEmptyError'));
      return;
    }

    try {
      const result = await crawlMutation.mutateAsync({
        datasourceId: datasource.id,
        schemas: parsedSchemas,
      });
      setCrawlResult(result);
    } catch {
      // Surfaced via crawlMutation.error
    }
  }

  const activePartition = activeTable
    ? parsePartitionInfo(activeTable.partition_info)
    : null;

  const crawlErrorText = crawlValidationError
    ? crawlValidationError
    : crawlMutation.error instanceof ApiError
      ? `${crawlMutation.error.errorCode}: ${crawlMutation.error.message}`
      : crawlMutation.error instanceof Error
        ? crawlMutation.error.message
        : null;

  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-black/45 backdrop-blur-[1px]"
      onClick={(e) => {
        if (e.target === e.currentTarget) {
          onClose();
        }
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="schema-explorer-title"
        className="w-full max-w-4xl h-full bg-[var(--sl-surface)] border-l border-[var(--sl-border-strong)] shadow-2xl flex flex-col"
      >
        {/* Drawer Header */}
        <div className="px-5 py-4 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex flex-wrap items-center justify-between gap-3">
          <div className="min-w-0">
            <div className="flex items-center gap-2 text-[11px] font-mono uppercase tracking-wider text-[var(--sl-accent)]">
              <Database className="w-3.5 h-3.5" />
              <span>{t('explorer.title')}</span>
            </div>
            <div className="mt-0.5 flex items-center gap-2 flex-wrap">
              <h2 id="schema-explorer-title" className="text-base font-bold tracking-tight truncate">
                {datasource.name}
              </h2>
              <span className="font-mono text-[11px] px-1.5 py-0.5 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)] text-[var(--sl-ink-muted)]">
                {datasource.dialect} · {datasource.host}:{datasource.port}/{datasource.database_name}
              </span>
            </div>
          </div>

          <div className="flex items-center gap-2">
            <Link
              to={`/models?datasource=${encodeURIComponent(datasource.id)}`}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md bg-[var(--sl-accent)] hover:bg-[var(--sl-accent-hover)] text-white dark:text-[#0C1014] text-xs font-semibold transition-colors"
            >
              <span>{t('explorer.openInStudio')}</span>
              <ArrowUpRight className="w-3.5 h-3.5" />
            </Link>
            <button
              type="button"
              onClick={onClose}
              aria-label={t('common.close')}
              className="p-1.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] hover:border-[var(--sl-border-strong)] text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)] transition-colors"
            >
              <X className="w-4 h-4" />
            </button>
          </div>
        </div>

        {/* Crawl Trigger Bar */}
        <div className="px-5 py-3.5 border-b border-[var(--sl-border)] bg-[var(--sl-bg)] space-y-2.5">
          <form onSubmit={handleCrawlSubmit} className="flex flex-col sm:flex-row sm:items-end gap-2.5">
            <div className="flex-1 min-w-0">
              <label
                htmlFor="crawl-schemas-input"
                className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
              >
                {t('explorer.schemasLabel')}
              </label>
              <input
                id="crawl-schemas-input"
                type="text"
                value={schemasInput}
                onChange={(e) => setSchemasInput(e.target.value)}
                placeholder={t('explorer.schemasPlaceholder')}
                className="w-full px-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-sm font-mono text-[var(--sl-ink)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
              />
            </div>

            <button
              type="submit"
              disabled={crawlMutation.isPending}
              className="inline-flex items-center justify-center gap-1.5 px-3.5 py-2 rounded-md border border-[var(--sl-accent)] bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] hover:bg-[var(--sl-accent)] hover:text-white dark:hover:text-[#0C1014] text-xs font-semibold transition-colors disabled:opacity-60 shrink-0"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${crawlMutation.isPending ? 'animate-spin' : ''}`} />
              <span>
                {crawlMutation.isPending
                  ? t('explorer.crawlingButton')
                  : t('explorer.crawlButton')}
              </span>
            </button>
          </form>

          {crawlResult && (
            <div
              data-testid="crawl-summary-banner"
              className="flex items-center gap-2 px-3 py-2 rounded-md border border-[var(--sl-emerald)]/30 bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)] text-xs font-mono"
            >
              <CheckCircle2 className="w-4 h-4 shrink-0" />
              <span>
                {t('explorer.crawlSuccessPrefix')} {crawlResult.tables_crawled}{' '}
                {t('explorer.crawlTablesUnit')}
              </span>
            </div>
          )}

          {crawlErrorText && (
            <div
              role="alert"
              className="flex items-start gap-2 px-3 py-2 rounded-md border border-[var(--sl-crimson)]/35 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] text-xs font-mono"
            >
              <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
              <span>{crawlErrorText}</span>
            </div>
          )}
        </div>

        {/* Split Table List + Column Details */}
        <div className="flex-1 min-h-0 grid grid-cols-1 md:grid-cols-12">
          {/* Left Pane: Searchable Table List */}
          <div className="md:col-span-4 border-b md:border-b-0 md:border-r border-[var(--sl-border)] flex flex-col min-h-0">
            <div className="p-3 border-b border-[var(--sl-border)] space-y-2">
              <div className="flex items-center justify-between text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
                <span>{t('explorer.tablesHeading')}</span>
                <span className="tabular-nums">
                  {filteredSnapshots.length}/{snapshots.length}
                </span>
              </div>
              <div className="relative">
                <Search className="w-3.5 h-3.5 text-[var(--sl-ink-subtle)] absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none" />
                <input
                  type="search"
                  aria-label={t('explorer.searchPlaceholder')}
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.target.value)}
                  placeholder={t('explorer.searchPlaceholder')}
                  className="w-full pl-8 pr-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
                />
              </div>
            </div>

            <div className="flex-1 overflow-y-auto divide-y divide-[var(--sl-border)]">
              {snapshotsQuery.isLoading ? (
                <div className="p-4 text-xs font-mono text-[var(--sl-ink-subtle)]">
                  {t('explorer.loadingSnapshots')}
                </div>
              ) : snapshotsQuery.error ? (
                <div className="p-4 text-xs font-mono text-[var(--sl-crimson)]">
                  {snapshotsQuery.error instanceof ApiError
                    ? `${snapshotsQuery.error.errorCode}: ${snapshotsQuery.error.message}`
                    : snapshotsQuery.error.message}
                </div>
              ) : snapshots.length === 0 ? (
                <div className="p-4 text-xs text-[var(--sl-ink-muted)] leading-relaxed">
                  {t('explorer.noSnapshots')}
                </div>
              ) : filteredSnapshots.length === 0 ? (
                <div className="p-4 text-xs text-[var(--sl-ink-muted)]">
                  {t('explorer.noMatches')}
                </div>
              ) : (
                filteredSnapshots.map((snap) => {
                  const key = tableKey(snap);
                  const isSelected = activeTable ? tableKey(activeTable) === key : false;
                  const part = parsePartitionInfo(snap.partition_info);

                  return (
                    <button
                      key={key}
                      type="button"
                      onClick={() => setSelectedTableKey(key)}
                      className={`w-full text-left px-3.5 py-2.5 transition-colors flex items-start justify-between gap-2 ${
                        isSelected
                          ? 'bg-[var(--sl-accent-soft)] text-[var(--sl-accent)]'
                          : 'hover:bg-[var(--sl-bg)] text-[var(--sl-ink)]'
                      }`}
                    >
                      <div className="min-w-0">
                        <div className="text-[10px] font-mono text-[var(--sl-ink-subtle)] truncate">
                          {snap.schema_name}
                        </div>
                        <div className="text-xs font-mono font-semibold truncate flex items-center gap-1.5">
                          <Table2 className="w-3.5 h-3.5 shrink-0 opacity-75" />
                          <span className="truncate">{snap.table_name}</span>
                        </div>
                      </div>
                      <div className="flex flex-col items-end gap-1 shrink-0">
                        <span className="text-[10px] font-mono text-[var(--sl-ink-subtle)] tabular-nums">
                          {snap.columns_json.length}c
                        </span>
                        {part && (
                          <span
                            className={`text-[9px] font-mono font-semibold px-1.5 py-0.5 rounded border ${partitionBadgeTone(part.strategy)}`}
                          >
                            {part.strategy}
                          </span>
                        )}
                      </div>
                    </button>
                  );
                })
              )}
            </div>
          </div>

          {/* Right Pane: Column & Partition Details */}
          <div className="md:col-span-8 flex flex-col min-h-0 overflow-y-auto p-4 space-y-4">
            {!activeTable ? (
              <div className="h-full flex items-center justify-center text-xs text-[var(--sl-ink-subtle)] font-mono">
                {t('explorer.selectTablePrompt')}
              </div>
            ) : (
              <>
                <div className="sl-card rounded-lg p-3.5 space-y-2">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="font-mono text-sm font-bold text-[var(--sl-ink)]">
                      {activeTable.schema_name}.{activeTable.table_name}
                    </div>
                    {activeTable.crawled_at && (
                      <span className="text-[11px] font-mono text-[var(--sl-ink-subtle)]">
                        {t('explorer.crawledAtLabel')}: {activeTable.crawled_at}
                      </span>
                    )}
                  </div>

                  {activeTable.table_comment && (
                    <p className="text-xs text-[var(--sl-ink-muted)]">
                      {activeTable.table_comment}
                    </p>
                  )}

                  {activePartition && (
                    <div className="flex flex-wrap items-center gap-2 pt-1">
                      <span className="inline-flex items-center gap-1 text-[11px] font-mono text-[var(--sl-ink-muted)]">
                        <Layers className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
                        <span>{t('explorer.partitionLabel')}:</span>
                      </span>
                      <span
                        data-testid="partition-strategy-badge"
                        className={`font-mono text-[11px] font-semibold px-2 py-0.5 rounded border ${partitionBadgeTone(activePartition.strategy)}`}
                      >
                        {activePartition.strategy}
                      </span>
                      {activePartition.columns.length > 0 && (
                        <span className="font-mono text-xs text-[var(--sl-ink)]">
                          ({activePartition.columns.join(', ')})
                        </span>
                      )}
                    </div>
                  )}
                </div>

                <div className="sl-card rounded-lg overflow-hidden">
                  <div className="px-3.5 py-2.5 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-muted)]">
                    {t('explorer.columnsHeading')} ({activeTable.columns_json.length})
                  </div>
                  <div className="overflow-x-auto">
                    <table className="w-full text-left border-collapse text-xs">
                      <thead>
                        <tr className="border-b border-[var(--sl-border)] bg-[var(--sl-bg)] text-[11px] font-mono text-[var(--sl-ink-subtle)]">
                          <th className="px-3.5 py-2 font-semibold">{t('explorer.colName')}</th>
                          <th className="px-3.5 py-2 font-semibold">{t('explorer.colType')}</th>
                          <th className="px-3.5 py-2 font-semibold">{t('explorer.colNullable')}</th>
                          <th className="px-3.5 py-2 font-semibold">{t('explorer.colComment')}</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-[var(--sl-border)]">
                        {activeTable.columns_json.map((col) => (
                          <tr key={col.name} className="hover:bg-[var(--sl-bg)]/60">
                            <td className="px-3.5 py-2 font-mono font-medium text-[var(--sl-ink)] whitespace-nowrap">
                              <div className="inline-flex items-center gap-1.5">
                                <span>{col.name}</span>
                                {col.is_pk && (
                                  <span className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] border border-[var(--sl-amber)]/30 text-[10px] font-semibold">
                                    <Key className="w-2.5 h-2.5" />
                                    <span>{t('explorer.pkBadge')}</span>
                                  </span>
                                )}
                              </div>
                            </td>
                            <td className="px-3.5 py-2 font-mono text-[var(--sl-ink-muted)] whitespace-nowrap">
                              {col.type}
                            </td>
                            <td className="px-3.5 py-2 font-mono whitespace-nowrap">
                              <span
                                className={`px-1.5 py-0.5 rounded text-[10px] font-semibold ${
                                  col.nullable
                                    ? 'bg-[var(--sl-bg)] text-[var(--sl-ink-subtle)] border border-[var(--sl-border)]'
                                    : 'bg-[var(--sl-accent-soft)] text-[var(--sl-accent)]'
                                }`}
                              >
                                {col.nullable ? t('explorer.nullableYes') : t('explorer.nullableNo')}
                              </span>
                            </td>
                            <td className="px-3.5 py-2 text-[var(--sl-ink-muted)]">
                              {col.comment ?? t('common.none')}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              </>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
