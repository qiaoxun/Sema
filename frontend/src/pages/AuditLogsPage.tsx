import { sql as sqlLang } from '@codemirror/lang-sql';
import { EditorView } from '@codemirror/view';
import CodeMirror from '@uiw/react-codemirror';
import {
  AlertCircle,
  ChevronLeft,
  ChevronRight,
  Clock,
  Filter,
  GitBranch,
  Lock,
  RefreshCw,
  RotateCcw,
  ScrollText,
  Sparkles,
  Terminal,
  X,
} from 'lucide-react';
import { useEffect, useMemo, useState, type FormEvent } from 'react';
import {
  listExploratoryCandidates,
  promoteExploratoryCandidate,
  useAuditLogsQuery,
  type AuditQueryParams,
  type ExploratoryCandidate,
} from '../lib/adminApi';
import { explainQueryLineage, type ExplainQueryLineageResponse } from '../lib/agentApi';
import { ApiError, type AuditLogEntry } from '../lib/api';
import { useAuth } from '../lib/auth';
import { useI18n } from '../lib/i18n';
import { useTheme } from '../lib/theme';

const STATUS_OPTIONS = [
  'success',
  'blocked',
  'validation_error',
  'rate_limited',
  'timeout',
  'db_error',
] as const;

const PAGE_LIMIT = 20;

interface FilterDraft {
  status: string;
  user_id: string;
  domain_name: string;
  query_id: string;
  tenant_id: string;
  start_time: string;
  end_time: string;
}

const EMPTY_DRAFT: FilterDraft = {
  status: '',
  user_id: '',
  domain_name: '',
  query_id: '',
  tenant_id: '',
  start_time: '',
  end_time: '',
};

function statusBadgeStyle(status: string): string {
  switch (status) {
    case 'success':
      return 'bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)] border-[var(--sl-emerald)]/30';
    case 'validation_error':
    case 'rate_limited':
      return 'bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] border-[var(--sl-amber)]/30';
    case 'blocked':
    case 'timeout':
    case 'db_error':
      return 'bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] border-[var(--sl-crimson)]/30';
    default:
      return 'bg-[var(--sl-bg)] text-[var(--sl-ink-muted)] border-[var(--sl-border)]';
  }
}

function normalizeTimeParam(raw: string): string | undefined {
  const trimmed = raw.trim();
  if (!trimmed) return undefined;
  const parsed = new Date(trimmed);
  if (!Number.isNaN(parsed.getTime()) && !trimmed.endsWith('Z') && !/[+-]\d{2}:\d{2}$/.test(trimmed)) {
    return parsed.toISOString();
  }
  return trimmed;
}

function formatTiming(compileMs: number | null, execMs: number | null): string {
  const c = compileMs != null ? `${compileMs}ms` : '—';
  const e = execMs != null ? `${execMs}ms` : '—';
  return `${c} / ${e}`;
}

export function AuditLogsPage() {
  const { caller } = useAuth();
  const { t } = useI18n();
  const { theme } = useTheme();
  const isPlatformAdmin = Boolean(caller?.is_platform_admin);
  const canViewCompiledSql = Boolean(caller?.can_view_compiled_sql);

  const [draft, setDraft] = useState<FilterDraft>(EMPTY_DRAFT);
  const [applied, setApplied] = useState<FilterDraft>(EMPTY_DRAFT);
  const [offset, setOffset] = useState(0);
  const [selectedEntry, setSelectedEntry] = useState<AuditLogEntry | null>(null);
  const [lineageData, setLineageData] = useState<ExplainQueryLineageResponse | null>(null);
  const [lineageLoading, setLineageLoading] = useState(false);
  const [lineageError, setLineageError] = useState<string | null>(null);
  const [candidatesOpen, setCandidatesOpen] = useState(false);
  const [candidates, setCandidates] = useState<ExploratoryCandidate[]>([]);
  const [candidatesLoading, setCandidatesLoading] = useState(false);
  const [candidatesError, setCandidatesError] = useState<string | null>(null);
  const [promotionMsg, setPromotionMsg] = useState<string | null>(null);

  async function handleOpenCandidates() {
    setCandidatesOpen(true);
    setCandidatesLoading(true);
    setCandidatesError(null);
    setPromotionMsg(null);
    try {
      const res = await listExploratoryCandidates({ min_count: 1, limit: 30 });
      setCandidates(res.items);
    } catch (err) {
      setCandidatesError(err instanceof Error ? err.message : 'Failed to load candidates');
    } finally {
      setCandidatesLoading(false);
    }
  }

  async function handlePromoteCandidate(cand: ExploratoryCandidate) {
    if (!cand.domain_name || !cand.sample_dsl) return;
    setPromotionMsg(null);
    setCandidatesError(null);
    try {
      const res = await promoteExploratoryCandidate(cand.domain_name, {
        sample_dsl: cand.sample_dsl,
        save_as_draft: true,
        include_verified_query: true,
      });
      setPromotionMsg(
        `Saved draft ${res.draft ? `v${res.draft.version_num} ` : ''}for ${cand.domain_name}.${res.preview.metric_name}`,
      );
    } catch (err) {
      setCandidatesError(err instanceof Error ? err.message : 'Failed to promote candidate');
    }
  }

  async function handleLoadLineage(queryId: string) {
    setLineageLoading(true);
    setLineageError(null);
    try {
      const res = await explainQueryLineage(queryId);
      setLineageData(res);
    } catch (err) {
      setLineageError(err instanceof Error ? err.message : 'Failed to fetch lineage');
    } finally {
      setLineageLoading(false);
    }
  }

  const queryParams = useMemo<AuditQueryParams>(() => {
    const params: AuditQueryParams = {
      limit: PAGE_LIMIT,
      offset,
    };
    if (applied.status) params.status = applied.status;
    if (applied.user_id.trim()) params.user_id = applied.user_id.trim();
    if (applied.domain_name.trim()) params.domain_name = applied.domain_name.trim();
    if (applied.query_id.trim()) params.query_id = applied.query_id.trim();
    if (isPlatformAdmin && applied.tenant_id.trim()) {
      params.tenant_id = applied.tenant_id.trim();
    }
    const startIso = normalizeTimeParam(applied.start_time);
    const endIso = normalizeTimeParam(applied.end_time);
    if (startIso) params.start_time = startIso;
    if (endIso) params.end_time = endIso;
    return params;
  }, [applied, offset, isPlatformAdmin]);

  const auditQuery = useAuditLogsQuery(queryParams);

  const sqlExtensions = useMemo(
    () => [
      sqlLang(),
      EditorView.lineWrapping,
      EditorView.theme({
        '&': {
          fontSize: '12px',
          fontFamily:
            '"JetBrains Mono", "SFMono-Regular", Menlo, Monaco, Consolas, monospace',
        },
      }),
    ],
    [],
  );

  useEffect(() => {
    if (!selectedEntry) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === 'Escape') {
        setSelectedEntry(null);
      }
    }
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [selectedEntry]);

  function handleApply(e: FormEvent) {
    e.preventDefault();
    setOffset(0);
    setApplied(draft);
  }

  function handleReset() {
    setDraft(EMPTY_DRAFT);
    setApplied(EMPTY_DRAFT);
    setOffset(0);
  }

  const pageData = auditQuery.data;
  const items = pageData?.items ?? [];
  const total = pageData?.total ?? 0;
  const currentLimit = pageData?.limit ?? PAGE_LIMIT;
  const rangeStart = total === 0 ? 0 : offset + 1;
  const rangeEnd = Math.min(total, offset + items.length);
  const canPrev = offset > 0;
  const canNext = offset + currentLimit < total;

  return (
    <div className="space-y-5">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
        <div>
          <h2 className="text-xl font-bold tracking-tight">{t('audit.title')}</h2>
          <p className="mt-1 text-sm text-[var(--sl-ink-muted)]">
            {t('audit.subtitle')}
          </p>
        </div>
        <div className="flex items-center gap-2 self-start sm:self-auto">
          <button
            type="button"
            onClick={() => void handleOpenCandidates()}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border border-[var(--sl-accent)]/40 bg-[var(--sl-accent-soft)] hover:bg-[var(--sl-accent)] hover:text-white dark:hover:text-[#0C1014] text-xs font-semibold text-[var(--sl-accent)] transition-colors"
          >
            <Sparkles className="w-3.5 h-3.5" />
            <span>Exploratory Candidates</span>
          </button>

          <button
            type="button"
            onClick={() => void auditQuery.refetch()}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] hover:border-[var(--sl-accent)] text-xs font-medium text-[var(--sl-ink)] transition-colors"
          >
            <RefreshCw
              className={`w-3.5 h-3.5 text-[var(--sl-accent)] ${
                auditQuery.isFetching ? 'animate-spin' : ''
              }`}
            />
            <span>{t('common.refresh')}</span>
          </button>
        </div>
      </div>

      {/* Filter Bar */}
      <form
        onSubmit={handleApply}
        className="sl-card rounded-lg p-4 space-y-3"
        data-testid="audit-filter-form"
      >
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
          <div>
            <label
              htmlFor="audit-filter-status"
              className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
            >
              {t('audit.filterStatus')}
            </label>
            <select
              id="audit-filter-status"
              value={draft.status}
              onChange={(e) => setDraft((prev) => ({ ...prev, status: e.target.value }))}
              className="w-full px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
            >
              <option value="">{t('audit.filterStatusAll')}</option>
              {STATUS_OPTIONS.map((st) => (
                <option key={st} value={st}>
                  {st}
                </option>
              ))}
            </select>
          </div>

          <div>
            <label
              htmlFor="audit-filter-user"
              className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
            >
              {t('audit.filterUserId')}
            </label>
            <input
              id="audit-filter-user"
              type="text"
              value={draft.user_id}
              onChange={(e) => setDraft((prev) => ({ ...prev, user_id: e.target.value }))}
              placeholder={t('audit.filterUserIdPlaceholder')}
              className="w-full px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
            />
          </div>

          <div>
            <label
              htmlFor="audit-filter-domain"
              className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
            >
              {t('audit.filterDomainName')}
            </label>
            <input
              id="audit-filter-domain"
              type="text"
              value={draft.domain_name}
              onChange={(e) =>
                setDraft((prev) => ({ ...prev, domain_name: e.target.value }))
              }
              placeholder={t('audit.filterDomainPlaceholder')}
              className="w-full px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
            />
          </div>

          <div>
            <label
              htmlFor="audit-filter-query-id"
              className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
            >
              {t('audit.filterQueryId')}
            </label>
            <input
              id="audit-filter-query-id"
              type="text"
              value={draft.query_id}
              onChange={(e) =>
                setDraft((prev) => ({ ...prev, query_id: e.target.value }))
              }
              placeholder={t('audit.filterQueryIdPlaceholder')}
              className="w-full px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
            />
          </div>

          {isPlatformAdmin && (
            <div>
              <label
                htmlFor="audit-filter-tenant"
                className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
              >
                {t('audit.filterTenantId')}
              </label>
              <input
                id="audit-filter-tenant"
                type="text"
                value={draft.tenant_id}
                onChange={(e) =>
                  setDraft((prev) => ({ ...prev, tenant_id: e.target.value }))
                }
                placeholder={t('audit.filterTenantPlaceholder')}
                className="w-full px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
              />
            </div>
          )}

          <div>
            <label
              htmlFor="audit-filter-start"
              className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
            >
              {t('audit.filterStartTime')}
            </label>
            <input
              id="audit-filter-start"
              type="datetime-local"
              value={draft.start_time}
              onChange={(e) =>
                setDraft((prev) => ({ ...prev, start_time: e.target.value }))
              }
              className="w-full px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
            />
          </div>

          <div>
            <label
              htmlFor="audit-filter-end"
              className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
            >
              {t('audit.filterEndTime')}
            </label>
            <input
              id="audit-filter-end"
              type="datetime-local"
              value={draft.end_time}
              onChange={(e) =>
                setDraft((prev) => ({ ...prev, end_time: e.target.value }))
              }
              className="w-full px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
            />
          </div>

          <div className="flex items-end gap-2">
            <button
              type="submit"
              data-testid="audit-apply-filters"
              className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-md bg-[var(--sl-accent)] hover:bg-[var(--sl-accent-hover)] text-white dark:text-[#0C1014] text-xs font-semibold transition-colors"
            >
              <Filter className="w-3.5 h-3.5" />
              <span>{t('audit.applyFilters')}</span>
            </button>
            <button
              type="button"
              data-testid="audit-reset-filters"
              onClick={handleReset}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] text-xs font-medium text-[var(--sl-ink)] transition-colors"
            >
              <RotateCcw className="w-3.5 h-3.5" />
              <span>{t('audit.resetFilters')}</span>
            </button>
          </div>
        </div>
      </form>

      {/* Table Card */}
      <div className="sl-card rounded-lg overflow-hidden">
        {auditQuery.isLoading ? (
          <div className="p-6 text-xs font-mono text-[var(--sl-ink-subtle)] flex items-center gap-2">
            <Clock className="w-4 h-4 text-[var(--sl-accent)] animate-spin" />
            <span>{t('audit.loading')}</span>
          </div>
        ) : auditQuery.error ? (
          <div
            role="alert"
            className="p-4 flex items-start gap-2 text-xs font-mono text-[var(--sl-crimson)] bg-[var(--sl-crimson-soft)]"
          >
            <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
            <div>
              <div className="font-semibold">{t('audit.loadError')}</div>
              <div>
                {auditQuery.error instanceof ApiError
                  ? `${auditQuery.error.errorCode}: ${auditQuery.error.message}`
                  : auditQuery.error.message}
              </div>
            </div>
          </div>
        ) : items.length === 0 ? (
          <div className="p-8 text-center text-xs font-mono text-[var(--sl-ink-subtle)] space-y-2">
            <ScrollText className="w-6 h-6 mx-auto opacity-50" />
            <div>{t('audit.empty')}</div>
          </div>
        ) : (
          <>
            <div className="overflow-x-auto">
              <table className="w-full text-left border-collapse text-xs">
                <thead>
                  <tr className="border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] font-mono text-[11px] text-[var(--sl-ink-subtle)]">
                    <th className="px-3.5 py-2.5 font-semibold">{t('audit.colCreatedAt')}</th>
                    <th className="px-3.5 py-2.5 font-semibold">{t('audit.colStatus')}</th>
                    <th className="px-3.5 py-2.5 font-semibold">{t('audit.colTool')}</th>
                    <th className="px-3.5 py-2.5 font-semibold">{t('audit.colDomain')}</th>
                    <th className="px-3.5 py-2.5 font-semibold">{t('audit.colUser')}</th>
                    <th className="px-3.5 py-2.5 font-semibold">{t('audit.colTenant')}</th>
                    <th className="px-3.5 py-2.5 font-semibold">{t('audit.colTiming')}</th>
                    <th className="px-3.5 py-2.5 font-semibold">{t('audit.colRows')}</th>
                    <th className="px-3.5 py-2.5 font-semibold">{t('audit.colErrorCode')}</th>
                    <th className="px-3.5 py-2.5 font-semibold">{t('audit.colTraceId')}</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[var(--sl-border)] font-mono">
                  {items.map((entry) => (
                    <tr
                      key={entry.query_id}
                      data-testid={`audit-row-${entry.query_id}`}
                      onClick={() => setSelectedEntry(entry)}
                      className="cursor-pointer hover:bg-[var(--sl-accent-soft)]/35 transition-colors"
                    >
                      <td className="px-3.5 py-2.5 whitespace-nowrap text-[var(--sl-ink-muted)]">
                        {entry.created_at}
                      </td>
                      <td className="px-3.5 py-2.5 whitespace-nowrap">
                        <span
                          className={`inline-block px-2 py-0.5 rounded border text-[10px] font-semibold ${statusBadgeStyle(entry.status)}`}
                        >
                          {entry.status}
                        </span>
                      </td>
                      <td className="px-3.5 py-2.5 whitespace-nowrap text-[var(--sl-ink)]">
                        {entry.tool_name}
                      </td>
                      <td className="px-3.5 py-2.5 whitespace-nowrap text-[var(--sl-ink)]">
                        {entry.domain_name ?? t('common.none')}
                      </td>
                      <td className="px-3.5 py-2.5 whitespace-nowrap text-[var(--sl-ink-muted)]">
                        {entry.user_id}
                      </td>
                      <td className="px-3.5 py-2.5 whitespace-nowrap text-[var(--sl-ink-muted)]">
                        {entry.tenant_id}
                      </td>
                      <td className="px-3.5 py-2.5 whitespace-nowrap text-[var(--sl-ink)] tabular-nums">
                        {formatTiming(entry.compile_ms, entry.exec_ms)}
                      </td>
                      <td className="px-3.5 py-2.5 whitespace-nowrap tabular-nums">
                        <div className="inline-flex items-center gap-1.5">
                          <span>
                            {entry.row_count != null ? entry.row_count : t('common.none')}
                          </span>
                          {entry.is_truncated && (
                            <span className="px-1 py-0.5 rounded bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] text-[9px] font-semibold">
                              {t('audit.truncatedBadge')}
                            </span>
                          )}
                        </div>
                      </td>
                      <td className="px-3.5 py-2.5 whitespace-nowrap text-[var(--sl-crimson)]">
                        {entry.error_code ?? t('common.none')}
                      </td>
                      <td className="px-3.5 py-2.5 whitespace-nowrap text-[var(--sl-ink-subtle)]">
                        {entry.trace_id}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            {/* Pagination Footer */}
            <div className="px-4 py-3 border-t border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex flex-wrap items-center justify-between gap-3 text-xs font-mono">
              <div className="text-[var(--sl-ink-muted)] tabular-nums" data-testid="audit-pagination-summary">
                {t('audit.showingRange')} {rangeStart}–{rangeEnd} / {total}{' '}
                {t('audit.totalRecords')}
              </div>

              <div className="flex items-center gap-2">
                <button
                  type="button"
                  data-testid="audit-prev-page"
                  disabled={!canPrev}
                  onClick={() => setOffset(Math.max(0, offset - currentLimit))}
                  className="inline-flex items-center gap-1 px-2.5 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] hover:border-[var(--sl-accent)] disabled:opacity-45"
                >
                  <ChevronLeft className="w-3.5 h-3.5" />
                  <span>{t('audit.prevPage')}</span>
                </button>
                <button
                  type="button"
                  data-testid="audit-next-page"
                  disabled={!canNext}
                  onClick={() => setOffset(offset + currentLimit)}
                  className="inline-flex items-center gap-1 px-2.5 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] hover:border-[var(--sl-accent)] disabled:opacity-45"
                >
                  <span>{t('audit.nextPage')}</span>
                  <ChevronRight className="w-3.5 h-3.5" />
                </button>
              </div>
            </div>
          </>
        )}
      </div>

      {/* Detail Slide-Over Drawer */}
      {selectedEntry && (
        <div
          className="fixed inset-0 z-50 flex justify-end bg-black/45 backdrop-blur-[1px]"
          onClick={(e) => {
            if (e.target === e.currentTarget) {
              setSelectedEntry(null);
            }
          }}
        >
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby="audit-drawer-title"
            data-testid="audit-detail-drawer"
            className="w-full max-w-2xl h-full bg-[var(--sl-surface)] border-l border-[var(--sl-border-strong)] shadow-2xl flex flex-col"
          >
            {/* Drawer Header */}
            <div className="px-5 py-4 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex items-center justify-between gap-3">
              <div className="min-w-0 space-y-1">
                <div className="flex items-center gap-2">
                  <ScrollText className="w-4 h-4 text-[var(--sl-accent)]" />
                  <h3 id="audit-drawer-title" className="text-sm font-bold tracking-tight">
                    {t('audit.drawerTitle')}
                  </h3>
                  <span
                    className={`px-2 py-0.5 rounded border font-mono text-[10px] font-semibold ${statusBadgeStyle(selectedEntry.status)}`}
                  >
                    {selectedEntry.status}
                  </span>
                </div>
                <div className="font-mono text-xs text-[var(--sl-ink-muted)] truncate">
                  {selectedEntry.query_id}
                </div>
              </div>

              <button
                type="button"
                onClick={() => setSelectedEntry(null)}
                aria-label={t('common.close')}
                className="p-1.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] hover:border-[var(--sl-border-strong)] text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            {/* Drawer Body */}
            <div className="flex-1 overflow-y-auto p-5 space-y-5">
              {/* Metadata Grid */}
              <div className="space-y-2">
                <div className="text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
                  {t('audit.drawerMetadata')}
                </div>
                <div className="grid grid-cols-2 gap-2.5 text-xs font-mono">
                  <div className="p-2.5 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)]">
                    <div className="text-[10px] text-[var(--sl-ink-subtle)]">
                      {t('audit.colTraceId')}
                    </div>
                    <div className="mt-0.5 break-all">{selectedEntry.trace_id}</div>
                  </div>
                  <div className="p-2.5 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)]">
                    <div className="text-[10px] text-[var(--sl-ink-subtle)]">
                      {t('audit.colCreatedAt')}
                    </div>
                    <div className="mt-0.5">{selectedEntry.created_at}</div>
                  </div>
                  <div className="p-2.5 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)]">
                    <div className="text-[10px] text-[var(--sl-ink-subtle)]">
                      {t('audit.colTenant')} / {t('audit.colUser')}
                    </div>
                    <div className="mt-0.5">
                      {selectedEntry.tenant_id} / {selectedEntry.user_id}
                    </div>
                  </div>
                  <div className="p-2.5 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)]">
                    <div className="text-[10px] text-[var(--sl-ink-subtle)]">
                      {t('audit.colDomain')} · {t('playground.resultDatasourceLabel')}
                    </div>
                    <div className="mt-0.5">
                      {selectedEntry.domain_name ?? '—'} ·{' '}
                      {selectedEntry.datasource_name ?? '—'}
                    </div>
                  </div>
                  <div className="p-2.5 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)]">
                    <div className="text-[10px] text-[var(--sl-ink-subtle)]">
                      {t('audit.colTiming')}
                    </div>
                    <div className="mt-0.5">
                      {formatTiming(selectedEntry.compile_ms, selectedEntry.exec_ms)}
                    </div>
                  </div>
                  <div className="p-2.5 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)]">
                    <div className="text-[10px] text-[var(--sl-ink-subtle)]">
                      {t('audit.colRows')} / {t('audit.colErrorCode')}
                    </div>
                    <div className="mt-0.5">
                      {selectedEntry.row_count ?? '—'} /{' '}
                      {selectedEntry.error_code ?? '—'}
                      {selectedEntry.db_error_code
                        ? ` (${t('audit.drawerDbErrorCode')}: ${selectedEntry.db_error_code})`
                        : ''}
                    </div>
                  </div>
                </div>
              </div>

              {/* request_dsl */}
              <div className="space-y-2">
                <div className="text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
                  {t('audit.drawerRequestDsl')}
                </div>
                {selectedEntry.request_dsl ? (
                  <pre
                    data-testid="audit-drawer-request-dsl"
                    className="p-3 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)] overflow-x-auto"
                  >
                    {JSON.stringify(selectedEntry.request_dsl, null, 2)}
                  </pre>
                ) : (
                  <div className="p-3 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink-subtle)]">
                    {t('audit.drawerNoDsl')}
                  </div>
                )}
              </div>

              {/* compiled_sql */}
              <div className="space-y-2">
                <div className="flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
                  <Terminal className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
                  <span>{t('audit.drawerCompiledSql')}</span>
                </div>

                {canViewCompiledSql &&
                selectedEntry.compiled_sql !== null &&
                selectedEntry.compiled_sql !== '[redacted]' ? (
                  <div
                    data-testid="audit-drawer-compiled-sql"
                    className="rounded-md overflow-hidden border border-[var(--sl-border-strong)]"
                  >
                    <CodeMirror
                      value={selectedEntry.compiled_sql}
                      readOnly
                      editable={false}
                      theme={theme === 'dark' ? 'dark' : 'light'}
                      extensions={sqlExtensions}
                      basicSetup={{
                        lineNumbers: true,
                        foldGutter: false,
                        highlightActiveLine: false,
                        autocompletion: false,
                      }}
                    />
                  </div>
                ) : (
                  <div
                    data-testid="audit-sql-masked-notice"
                    className="rounded-md border border-[var(--sl-amber)]/35 bg-[var(--sl-amber-soft)] p-3 flex items-start gap-2.5 text-xs"
                  >
                    <Lock className="w-4 h-4 text-[var(--sl-amber)] shrink-0 mt-0.5" />
                    <div>
                      <div className="font-semibold text-[var(--sl-amber)]">
                        {t('audit.drawerSqlMaskedRoleTitle')}
                      </div>
                      <p className="mt-0.5 text-[var(--sl-ink-muted)]">
                        {!canViewCompiledSql
                          ? t('audit.drawerSqlMaskedRoleDesc')
                          : t('audit.drawerSqlEmptyDesc')}
                      </p>
                    </div>
                  </div>
                )}
              </div>

              {/* Lineage Trace */}
              <div className="space-y-2">
                <div className="flex items-center justify-between">
                  <div className="flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
                    <GitBranch className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
                    <span>Query Lineage</span>
                  </div>
                  <button
                    type="button"
                    onClick={() => void handleLoadLineage(selectedEntry.query_id)}
                    disabled={lineageLoading}
                    className="px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] text-[11px] font-mono transition-colors disabled:opacity-50"
                  >
                    {lineageLoading ? 'Loading…' : 'Inspect Lineage'}
                  </button>
                </div>
                {lineageError && (
                  <div className="p-2.5 rounded border border-[var(--sl-crimson)]/40 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] text-xs font-mono">
                    {lineageError}
                  </div>
                )}
                {lineageData && lineageData.query_id === selectedEntry.query_id && (
                  <pre className="p-3 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)] overflow-x-auto">
                    {JSON.stringify(lineageData.lineage, null, 2)}
                  </pre>
                )}
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Exploratory Candidates Drawer */}
      {candidatesOpen && (
        <div
          className="fixed inset-0 z-50 flex justify-end bg-black/45 backdrop-blur-[1px]"
          onClick={(e) => {
            if (e.target === e.currentTarget) setCandidatesOpen(false);
          }}
        >
          <div
            role="dialog"
            aria-modal="true"
            className="w-full max-w-2xl h-full bg-[var(--sl-surface)] border-l border-[var(--sl-border-strong)] shadow-2xl flex flex-col"
          >
            <div className="px-5 py-4 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex items-center justify-between">
              <div>
                <div className="text-[11px] font-mono uppercase tracking-wider text-[var(--sl-accent)]">
                  Governance Flywheel
                </div>
                <h3 className="text-base font-bold">Repeated Exploratory Queries</h3>
              </div>
              <button
                type="button"
                onClick={() => setCandidatesOpen(false)}
                aria-label={t('common.close')}
                className="p-1.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] text-[var(--sl-ink-muted)]"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <div className="flex-1 overflow-y-auto p-4 space-y-3">
              {promotionMsg && (
                <div className="p-2.5 rounded border border-[var(--sl-emerald)]/40 bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)] text-xs font-mono">
                  {promotionMsg}
                </div>
              )}
              {candidatesError && (
                <div className="p-2.5 rounded border border-[var(--sl-crimson)]/40 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] text-xs font-mono">
                  {candidatesError}
                </div>
              )}
              {candidatesLoading ? (
                <div className="text-xs font-mono text-[var(--sl-ink-subtle)]">Loading candidates…</div>
              ) : candidates.length === 0 ? (
                <div className="text-xs text-[var(--sl-ink-muted)]">
                  No repeated exploratory queries found yet.
                </div>
              ) : (
                candidates.map((cand) => (
                  <div
                    key={`${cand.domain_name}-${cand.request_fingerprint}`}
                    className="rounded-lg border border-[var(--sl-border)] bg-[var(--sl-bg)] p-3 space-y-2 text-xs font-mono"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-bold text-[var(--sl-ink)]">
                        {cand.domain_name ?? 'unknown'} · {cand.occurrence_count} runs ({cand.distinct_users} users)
                      </span>
                      <button
                        type="button"
                        onClick={() => void handlePromoteCandidate(cand)}
                        disabled={!cand.domain_name || !cand.sample_dsl}
                        className="px-2.5 py-1 rounded bg-[var(--sl-accent)] text-white dark:text-[#0C1014] text-[11px] font-semibold disabled:opacity-50"
                      >
                        Promote to Draft
                      </button>
                    </div>
                    <div className="text-[10px] text-[var(--sl-ink-subtle)] truncate">
                      fingerprint: {cand.request_fingerprint}
                    </div>
                    {cand.sample_dsl && (
                      <pre className="p-2 rounded border border-[var(--sl-border)] bg-[var(--sl-surface)] text-[11px] overflow-x-auto">
                        {JSON.stringify(cand.sample_dsl, null, 2)}
                      </pre>
                    )}
                  </div>
                ))
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
