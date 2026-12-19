import {
  CheckCircle2,
  Database,
  GripVertical,
  Layers,
  PanelLeftClose,
  PanelLeftOpen,
  Plus,
  RefreshCw,
  Search,
  Table2,
} from 'lucide-react';
import { useEffect, useMemo, useState } from 'react';
import {
  useCrawlDatasourceMutation,
  useDatasourceSnapshotsQuery,
} from '../../lib/adminApi';
import type { DatasourcePublic, StoredTableSnapshot } from '../../lib/api';
import { useI18n } from '../../lib/i18n';

export const SL_TABLE_DRAG_MIME = 'application/x-sl-table-snapshot';

export interface DraggedTablePayload {
  snapshot: StoredTableSnapshot;
  datasourceName: string;
  datasourceId: string;
}

interface TablesPaletteProps {
  datasources: DatasourcePublic[];
  domainDatasourceName: string;
  contextDatasourceId?: string | null;
  existingPhysicalTables: Set<string>;
  collapsed: boolean;
  onToggleCollapse: () => void;
  onAddTable: (payload: DraggedTablePayload) => void;
}

function fullTableName(snap: StoredTableSnapshot): string {
  return snap.schema_name ? `${snap.schema_name}.${snap.table_name}` : snap.table_name;
}

export function TablesPalette({
  datasources,
  domainDatasourceName,
  contextDatasourceId,
  existingPhysicalTables,
  collapsed,
  onToggleCollapse,
  onAddTable,
}: TablesPaletteProps) {
  const { t } = useI18n();
  const [selectedDsId, setSelectedDsId] = useState<string>('');
  const [searchQuery, setSearchQuery] = useState<string>('');
  const [schemasInput, setSchemasInput] = useState<string>('public');

  const crawlMutation = useCrawlDatasourceMutation();

  // Keep palette datasource synced to domain.datasource (or contextDatasourceId) when available
  useEffect(() => {
    if (datasources.length === 0) {
      setSelectedDsId('');
      return;
    }
    const byDomain = domainDatasourceName
      ? datasources.find((d) => d.name === domainDatasourceName)
      : undefined;
    if (byDomain) {
      setSelectedDsId(byDomain.id);
      return;
    }
    const byContext = contextDatasourceId
      ? datasources.find((d) => d.id === contextDatasourceId)
      : undefined;
    if (byContext) {
      setSelectedDsId(byContext.id);
      return;
    }
    if (!datasources.some((d) => d.id === selectedDsId)) {
      setSelectedDsId(datasources[0].id);
    }
  }, [datasources, domainDatasourceName, contextDatasourceId, selectedDsId]);

  const activeDatasource = useMemo(
    () => datasources.find((d) => d.id === selectedDsId) ?? null,
    [datasources, selectedDsId],
  );

  useEffect(() => {
    if (!activeDatasource) return;
    setSchemasInput(
      activeDatasource.dialect === 'postgresql' ? 'public' : activeDatasource.database_name,
    );
  }, [activeDatasource]);

  const snapshotsQuery = useDatasourceSnapshotsQuery(selectedDsId || null);
  const snapshots = snapshotsQuery.data ?? [];

  const filteredSnapshots = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    if (!q) return snapshots;
    return snapshots.filter(
      (snap) =>
        snap.table_name.toLowerCase().includes(q) ||
        snap.schema_name.toLowerCase().includes(q),
    );
  }, [snapshots, searchQuery]);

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
      // handled gracefully via empty state / toast if needed
    }
  }

  if (collapsed) {
    return (
      <div
        data-testid="tables-palette-collapsed"
        className="sl-card rounded-lg p-2 flex flex-col items-center gap-3 self-stretch"
      >
        <button
          type="button"
          onClick={onToggleCollapse}
          aria-label={t('models.paletteExpand')}
          title={t('models.paletteExpand')}
          className="p-1.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] text-[var(--sl-ink-muted)] hover:text-[var(--sl-accent)] transition-colors"
        >
          <PanelLeftOpen className="w-4 h-4" />
        </button>
        <span
          style={{ writingMode: 'vertical-rl' }}
          className="font-mono text-[10px] uppercase tracking-widest text-[var(--sl-ink-subtle)] select-none py-2"
        >
          {t('models.paletteTitle')}
        </span>
      </div>
    );
  }

  return (
    <aside
      data-testid="tables-palette"
      className="sl-card rounded-lg overflow-hidden flex flex-col max-h-[680px]"
    >
      {/* Header */}
      <div className="px-3 py-2.5 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 min-w-0">
          <Database className="w-3.5 h-3.5 text-[var(--sl-accent)] shrink-0" />
          <span className="text-[11px] font-mono font-semibold uppercase tracking-wider text-[var(--sl-ink)] truncate">
            {t('models.paletteTitle')}
          </span>
        </div>
        <button
          type="button"
          onClick={onToggleCollapse}
          aria-label={t('models.paletteCollapse')}
          title={t('models.paletteCollapse')}
          className="p-1 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] text-[var(--sl-ink-muted)]"
        >
          <PanelLeftClose className="w-3.5 h-3.5" />
        </button>
      </div>

      {/* Controls */}
      <div className="p-2.5 border-b border-[var(--sl-border)] space-y-2 bg-[var(--sl-surface)]">
        {datasources.length === 0 ? (
          <div className="text-[11px] text-[var(--sl-ink-muted)]">
            {t('models.scaffold.noDatasources')}
          </div>
        ) : (
          <>
            <select
              aria-label={t('models.scaffold.datasourceLabel')}
              value={selectedDsId}
              onChange={(e) => setSelectedDsId(e.target.value)}
              className="w-full px-2 py-1.5 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
            >
              {datasources.map((ds) => (
                <option key={ds.id} value={ds.id}>
                  {ds.name} ({ds.dialect})
                </option>
              ))}
            </select>

            <div className="flex items-center gap-1">
              <input
                type="text"
                aria-label={t('explorer.schemasLabel')}
                value={schemasInput}
                onChange={(e) => setSchemasInput(e.target.value)}
                placeholder="public"
                className="flex-1 min-w-0 px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-[11px] font-mono text-[var(--sl-ink)]"
              />
              <button
                type="button"
                onClick={() => void handleCrawl()}
                disabled={crawlMutation.isPending || !selectedDsId}
                title={t('models.scaffold.crawlButton')}
                className="inline-flex items-center gap-1 px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] text-[11px] font-medium text-[var(--sl-ink)] disabled:opacity-50"
              >
                <RefreshCw
                  className={`w-3 h-3 text-[var(--sl-accent)] ${crawlMutation.isPending ? 'animate-spin' : ''}`}
                />
                <span>{t('models.scaffold.crawlButton')}</span>
              </button>
            </div>

            <div className="relative">
              <Search className="w-3.5 h-3.5 text-[var(--sl-ink-subtle)] absolute left-2 top-1/2 -translate-y-1/2 pointer-events-none" />
              <input
                type="text"
                aria-label={t('models.paletteSearchPlaceholder')}
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder={t('models.paletteSearchPlaceholder')}
                className="w-full pl-7 pr-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-[11px] text-[var(--sl-ink)]"
              />
            </div>
          </>
        )}
      </div>

      {/* Snapshot list */}
      <div className="flex-1 overflow-y-auto p-2 space-y-1.5 bg-[var(--sl-bg)]/50">
        {snapshotsQuery.isLoading ? (
          <div className="p-2 text-[11px] font-mono text-[var(--sl-ink-subtle)]">
            {t('explorer.loadingSnapshots')}
          </div>
        ) : filteredSnapshots.length === 0 ? (
          <div className="p-2 text-[11px] text-[var(--sl-ink-muted)] leading-relaxed">
            {t('models.scaffold.noSnapshots')}
          </div>
        ) : (
          filteredSnapshots.map((snap) => {
            const tblName = fullTableName(snap);
            const isAdded =
              existingPhysicalTables.has(tblName) ||
              existingPhysicalTables.has(snap.table_name);
            const hasPartition = Boolean(
              snap.partition_info &&
                Array.isArray((snap.partition_info as { columns?: unknown[] }).columns) &&
                ((snap.partition_info as { columns?: unknown[] }).columns?.length ?? 0) > 0,
            );

            return (
              <div
                key={tblName}
                data-testid={`palette-table-${tblName}`}
                draggable={Boolean(activeDatasource)}
                onDragStart={(e) => {
                  if (!activeDatasource) return;
                  const payload: DraggedTablePayload = {
                    snapshot: snap,
                    datasourceName: activeDatasource.name,
                    datasourceId: activeDatasource.id,
                  };
                  e.dataTransfer.setData(SL_TABLE_DRAG_MIME, JSON.stringify(payload));
                  e.dataTransfer.setData('text/plain', tblName);
                  e.dataTransfer.effectAllowed = 'copy';
                }}
                className="group rounded-md border border-[var(--sl-border)] bg-[var(--sl-surface)] hover:border-[var(--sl-accent)] px-2 py-2 transition-colors cursor-grab active:cursor-grabbing"
              >
                <div className="flex items-start justify-between gap-1.5">
                  <div className="flex items-start gap-1.5 min-w-0">
                    <GripVertical className="w-3.5 h-3.5 text-[var(--sl-ink-subtle)] mt-0.5 shrink-0" />
                    <div className="min-w-0">
                      <div className="flex items-center gap-1 font-mono text-[11px] font-semibold text-[var(--sl-ink)] truncate">
                        <Table2 className="w-3 h-3 text-[var(--sl-accent)] shrink-0" />
                        <span className="truncate">{snap.table_name}</span>
                      </div>
                      <div className="flex flex-wrap items-center gap-1 mt-0.5 text-[10px] font-mono text-[var(--sl-ink-subtle)]">
                        {snap.schema_name && <span>{snap.schema_name}</span>}
                        <span>· {snap.columns_json.length} cols</span>
                        {hasPartition && (
                          <span className="inline-flex items-center gap-0.5 text-[var(--sl-amber)]">
                            <Layers className="w-2.5 h-2.5" />
                            <span>part</span>
                          </span>
                        )}
                      </div>
                    </div>
                  </div>

                  {activeDatasource && (
                    <button
                      type="button"
                      data-testid={`palette-add-table-${tblName}`}
                      onClick={() =>
                        onAddTable({
                          snapshot: snap,
                          datasourceName: activeDatasource.name,
                          datasourceId: activeDatasource.id,
                        })
                      }
                      title={t('models.paletteAddButton')}
                      className={`shrink-0 inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded border text-[10px] font-semibold transition-colors ${
                        isAdded
                          ? 'border-[var(--sl-emerald)]/35 bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)]'
                          : 'border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] hover:text-[var(--sl-accent)] text-[var(--sl-ink-muted)]'
                      }`}
                    >
                      {isAdded ? (
                        <CheckCircle2 className="w-3 h-3" />
                      ) : (
                        <Plus className="w-3 h-3" />
                      )}
                      <span>{isAdded ? t('models.paletteAdded') : t('models.paletteAdd')}</span>
                    </button>
                  )}
                </div>
              </div>
            );
          })
        )}
      </div>

      <div className="px-2.5 py-1.5 border-t border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] text-[10px] text-[var(--sl-ink-subtle)]">
        {t('models.paletteDragHint')}
      </div>
    </aside>
  );
}
