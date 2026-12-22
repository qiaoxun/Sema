import { sql as sqlLang } from '@codemirror/lang-sql';
import { EditorView } from '@codemirror/view';
import CodeMirror from '@uiw/react-codemirror';
import {
  AlertTriangle,
  Check,
  Clock,
  Copy,
  Database,
  Filter,
  Lightbulb,
  Lock,
  ShieldAlert,
  Sparkles,
  Table2,
  Terminal,
} from 'lucide-react';
import { useMemo, useState } from 'react';
import { ApiError, type ExecuteExploratoryQueryResponse, type ExecuteSemanticQueryResponse } from '../../lib/api';
import { useI18n } from '../../lib/i18n';
import { useTheme } from '../../lib/theme';

interface QueryResultPanelProps {
  result: ExecuteSemanticQueryResponse | null;
  exploratoryResult?: ExecuteExploratoryQueryResponse | null;
  error: ApiError | Error | null;
  isLoading: boolean;
  canViewCompiledSql: boolean;
  onOpenJsonEditor?: () => void;
}

function formatCellValue(val: unknown): string {
  if (val === null || val === undefined) return 'NULL';
  if (typeof val === 'object') return JSON.stringify(val);
  return String(val);
}

function ResultTable({ result }: { result: ExecuteSemanticQueryResponse | ExecuteExploratoryQueryResponse }) {
  const { t } = useI18n();
  return (
    <div className="border-b border-[var(--sl-border)]">
      {result.rows.length === 0 ? (
        <div className="p-4 text-xs font-mono text-[var(--sl-ink-muted)]">
          {result.dry_run
            ? t('playground.resultNoRowsDryRun')
            : t('playground.resultNoRowsData')}
        </div>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-left border-collapse text-xs">
            <thead>
              <tr className="border-b border-[var(--sl-border)] bg-[var(--sl-bg)] font-mono">
                {result.columns.map((col) => (
                  <th key={col.name} className="px-3.5 py-2.5 whitespace-nowrap">
                    <div className="flex items-center gap-1.5">
                      <span className="font-semibold text-[var(--sl-ink)]">
                        {col.name}
                      </span>
                      <span className="text-[10px] px-1 py-0.5 rounded border border-[var(--sl-border)] text-[var(--sl-ink-subtle)]">
                        {col.role}:{col.type}
                      </span>
                      {'non_additive' in col && col.non_additive && (
                        <span className="text-[10px] px-1 py-0.5 rounded bg-[var(--sl-amber-soft)] text-[var(--sl-amber)]">
                          {t('playground.detailsNonAdditive')}
                        </span>
                      )}
                    </div>
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--sl-border)] font-mono">
              {result.rows.map((row, rowIdx) => (
                <tr key={rowIdx} className="hover:bg-[var(--sl-bg)]/60">
                  {result.columns.map((col) => (
                    <td
                      key={col.name}
                      className="px-3.5 py-2 whitespace-nowrap text-[var(--sl-ink)] tabular-nums"
                    >
                      {formatCellValue(row[col.name])}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

export function QueryResultPanel({
  result,
  exploratoryResult,
  error,
  isLoading,
  canViewCompiledSql,
  onOpenJsonEditor,
}: QueryResultPanelProps) {
  const { t } = useI18n();
  const { theme } = useTheme();
  const [copiedSql, setCopiedSql] = useState(false);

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

  async function handleCopySql(sqlText: string) {
    try {
      await navigator.clipboard.writeText(sqlText);
      setCopiedSql(true);
      setTimeout(() => setCopiedSql(false), 1500);
    } catch {
      // ignore clipboard errors in headless environments
    }
  }

  if (isLoading) {
    return (
      <div className="sl-card rounded-lg p-6 text-xs font-mono text-[var(--sl-ink-subtle)] flex items-center gap-2">
        <Clock className="w-4 h-4 text-[var(--sl-accent)] animate-spin" />
        <span>{t('playground.resultRunning')}</span>
      </div>
    );
  }

  if (error) {
    const isApiErr = error instanceof ApiError;
    const errorCode = isApiErr ? error.errorCode : 'REQUEST_ERROR';
    const status = isApiErr ? error.status : undefined;
    const retryable = isApiErr ? error.retryableByAgent : undefined;
    const suggestedFix = isApiErr ? error.suggestedFix : undefined;
    const details = isApiErr ? error.details : undefined;
    const traceId = isApiErr ? error.traceId : null;

    return (
      <div
        data-testid="self-healing-error-card"
        role="alert"
        className="sl-card rounded-lg border-[var(--sl-crimson)]/40 overflow-hidden"
      >
        <div className="px-4 py-3 border-b border-[var(--sl-crimson)]/25 bg-[var(--sl-crimson-soft)] flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <ShieldAlert className="w-4 h-4 text-[var(--sl-crimson)]" />
            <span className="text-xs font-bold text-[var(--sl-crimson)]">
              {t('playground.errorTitle')}
            </span>
            <span className="font-mono text-xs font-semibold px-2 py-0.5 rounded bg-[var(--sl-surface)] text-[var(--sl-crimson)] border border-[var(--sl-crimson)]/30">
              {errorCode}
            </span>
            {status !== undefined && (
              <span className="font-mono text-[11px] px-1.5 py-0.5 rounded bg-[var(--sl-surface)] text-[var(--sl-ink-muted)] border border-[var(--sl-border)]">
                HTTP {status}
              </span>
            )}
            {retryable !== undefined && (
              <span
                className={`font-mono text-[11px] font-semibold px-2 py-0.5 rounded ${
                  retryable
                    ? 'bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] border border-[var(--sl-amber)]/30'
                    : 'bg-[var(--sl-bg)] text-[var(--sl-ink-subtle)] border border-[var(--sl-border)]'
                }`}
              >
                {retryable
                  ? t('playground.errorRetryable')
                  : t('playground.errorNonRetryable')}
              </span>
            )}
          </div>

          {traceId && (
            <span className="font-mono text-[11px] text-[var(--sl-ink-muted)]">
              trace_id: {traceId}
            </span>
          )}
        </div>

        <div className="p-4 space-y-3">
          <p className="text-sm font-medium text-[var(--sl-ink)]">{error.message}</p>

          {suggestedFix && (
            <div className="rounded-md border border-[var(--sl-amber)]/35 bg-[var(--sl-amber-soft)] p-3 space-y-2">
              <div className="flex items-center justify-between gap-2">
                <span className="inline-flex items-center gap-1.5 text-xs font-bold text-[var(--sl-amber)]">
                  <Lightbulb className="w-3.5 h-3.5" />
                  <span>{t('playground.errorSuggestedFix')}</span>
                </span>
                {onOpenJsonEditor && (
                  <button
                    type="button"
                    onClick={onOpenJsonEditor}
                    className="inline-flex items-center gap-1 px-2.5 py-1 rounded border border-[var(--sl-amber)]/40 bg-[var(--sl-surface)] hover:border-[var(--sl-accent)] text-[11px] font-semibold text-[var(--sl-ink)] transition-colors"
                  >
                    <Sparkles className="w-3 h-3 text-[var(--sl-accent)]" />
                    <span>{t('playground.errorEditInJson')}</span>
                  </button>
                )}
              </div>
              <p className="text-xs font-mono text-[var(--sl-ink)] leading-relaxed">
                {suggestedFix}
              </p>
            </div>
          )}

          {details && Object.keys(details).length > 0 && (
            <div className="space-y-1">
              <div className="text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
                {t('playground.errorDetails')}
              </div>
              <pre className="p-3 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] text-[11px] font-mono text-[var(--sl-ink-muted)] overflow-x-auto">
                {JSON.stringify(details, null, 2)}
              </pre>
            </div>
          )}
        </div>
      </div>
    );
  }

  if (exploratoryResult) {
    const sql = exploratoryResult.lineage_summary.compiled_sql;
    const showSql = canViewCompiledSql && Boolean(sql?.trim()) && sql !== '[redacted]';
    const lineage = exploratoryResult.lineage_summary;
    return (
      <div className="sl-card min-w-0 overflow-hidden rounded-lg" data-testid="exploratory-result-panel">
        <header className="flex flex-wrap items-center gap-2 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] px-4 py-3 text-xs">
          <h3 className="font-bold">{t('playground.resultTitle')}</h3>
          {exploratoryResult.dry_run && <span className="rounded bg-[var(--sl-amber-soft)] px-2 py-0.5 font-mono text-[var(--sl-amber)]">{t('playground.resultDryRunBadge')}</span>}
          <span className="break-all rounded border border-[var(--sl-border)] px-2 py-0.5 font-mono text-[var(--sl-ink-muted)]">{t('playground.resultQueryId')}: {exploratoryResult.query_id}</span>
          <span className="rounded bg-[var(--sl-emerald-soft)] px-2 py-0.5 font-mono text-[var(--sl-emerald)]">{t('playground.resultLatencyLabel')}: {exploratoryResult.execution_time_ms}ms</span>
          <span className="rounded bg-[var(--sl-accent-soft)] px-2 py-0.5 font-mono text-[var(--sl-accent)]">{t('playground.exploratoryRows').replace('{count}', String(exploratoryResult.row_count))}</span>
        </header>
        <div data-testid="unverified-governance-banner" className="flex items-start gap-2 bg-[var(--sl-amber-soft)] px-4 py-3 text-xs text-[var(--sl-amber)]">
          <AlertTriangle aria-hidden="true" className="h-4 w-4 shrink-0" />
          <span><strong>{t('playground.unverified')}</strong> · {exploratoryResult.warning}</span>
        </div>
        <ResultTable result={exploratoryResult} />
        <div className="grid gap-3 p-4 text-xs sm:grid-cols-2">
          <section data-testid="exploratory-normalized-plan" className="min-w-0 rounded-md border border-[var(--sl-border)] p-3 sm:col-span-2">
            <h4 className="mb-2 font-semibold">{t('playground.normalizedPlan')}</h4>
            <pre className="max-h-72 overflow-auto rounded bg-[var(--sl-bg)] p-3 text-[var(--sl-ink-muted)]">{JSON.stringify(exploratoryResult.normalized_query, null, 2)}</pre>
          </section>
          {([
            ['exploratory-joins', 'playground.joinPaths', lineage.join_paths],
            ['exploratory-mandatory-policies', 'playground.mandatoryPolicies', lineage.mandatory_filter_policies],
            ['exploratory-caveats', 'playground.resultCaveats', lineage.caveats],
          ] as const).map(([id, title, values]) => (
            <section key={id} data-testid={id} className="min-w-0 rounded-md border border-[var(--sl-border)] p-3">
              <h4 className="mb-2 font-semibold">{t(title)}</h4>
              {values.length ? <ul className="list-disc space-y-1 break-words pl-4 text-[var(--sl-ink-muted)]">{values.map((value, i) => <li key={i}>{value}</li>)}</ul> : <p className="text-[var(--sl-ink-subtle)]">{t('common.none')}</p>}
            </section>
          ))}
          <section className="min-w-0 space-y-2 sm:col-span-2">
            <h4 className="font-semibold">{t('playground.resultCompiledSql')}</h4>
            {showSql ? <pre data-testid="exploratory-compiled-sql" className="overflow-x-auto rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] p-3">{sql}</pre> : <p data-testid="exploratory-sql-not-returned" className="text-[var(--sl-ink-muted)]">{t('playground.sqlNotReturned')}</p>}
          </section>
        </div>
      </div>
    );
  }

  if (!result) {
    return (
      <div className="sl-card rounded-lg p-6 text-xs font-mono text-[var(--sl-ink-subtle)]">
        {t(exploratoryResult === null ? 'playground.exploratoryEmpty' : 'playground.resultEmpty')}
      </div>
    );
  }

  const compiledSql = result.lineage_summary?.compiled_sql ?? null;
  const isSqlVisible =
    canViewCompiledSql &&
    typeof compiledSql === 'string' &&
    compiledSql.trim().length > 0 &&
    compiledSql !== '[redacted]';

  const metricDefinitionEntries = Object.entries(
    result.lineage_summary?.metric_definitions ?? {},
  );

  return (
    <div className="sl-card rounded-lg overflow-hidden space-y-0" data-testid="query-result-panel">
      {/* Telemetry Header */}
      <div className="px-4 py-3 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs font-bold tracking-tight">
            {t('playground.resultTitle')}
          </span>
          {result.dry_run && (
            <span className="font-mono text-[10px] font-semibold px-2 py-0.5 rounded bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] border border-[var(--sl-amber)]/30">
              {t('playground.resultDryRunBadge')}
            </span>
          )}
          <span className="font-mono text-[11px] px-2 py-0.5 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)] text-[var(--sl-ink-muted)]">
            {t('playground.resultQueryId')}: {result.query_id}
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-2 text-[11px] font-mono">
          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)] font-semibold tabular-nums">
            <Clock className="w-3 h-3" />
            <span>
              {t('playground.resultLatencyLabel')}: {result.execution_time_ms}ms
            </span>
          </span>
          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] font-semibold tabular-nums">
            <Table2 className="w-3 h-3" />
            <span>
              {t('playground.resultRowsLabel')}: {result.row_count}
            </span>
          </span>
          {result.lineage_summary?.datasource && (
            <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)] text-[var(--sl-ink-muted)]">
              <Database className="w-3 h-3" />
              <span>{result.lineage_summary.datasource}</span>
            </span>
          )}
        </div>
      </div>

      {/* Truncation Banner */}
      {result.is_truncated && (
        <div
          data-testid="truncation-warning-banner"
          className="px-4 py-2.5 border-b border-[var(--sl-amber)]/30 bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] flex items-center gap-2 text-xs font-mono"
        >
          <AlertTriangle className="w-4 h-4 shrink-0" />
          <span className="font-semibold">{t('playground.resultTruncatedTitle')}</span>
          {result.truncation_reason && <span>— {result.truncation_reason}</span>}
        </div>
      )}

      <ResultTable result={result} />

      {/* Governance & Provenance */}
      <div className="p-4 border-b border-[var(--sl-border)] bg-[var(--sl-bg)]/50 space-y-3">
        <div className="text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
          {t('playground.resultGovernanceTitle')}
        </div>

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
          {/* Applied Filters */}
          <div className="rounded-md border border-[var(--sl-border)] bg-[var(--sl-surface)] p-3 space-y-2">
            <div className="flex items-center gap-1.5 text-xs font-semibold text-[var(--sl-ink-muted)]">
              <Filter className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
              <span>{t('playground.resultAppliedFilters')}</span>
            </div>
            {result.lineage_summary.applied_filters.length === 0 ? (
              <div className="text-xs font-mono text-[var(--sl-ink-subtle)]">
                {t('playground.resultNoAppliedFilters')}
              </div>
            ) : (
              <div className="flex flex-wrap gap-1.5">
                {result.lineage_summary.applied_filters.map((flt, idx) => (
                  <span
                    key={`${idx}-${flt}`}
                    className="font-mono text-[11px] px-2 py-0.5 rounded border border-[var(--sl-accent)]/30 bg-[var(--sl-accent-soft)] text-[var(--sl-accent)]"
                  >
                    {flt}
                  </span>
                ))}
              </div>
            )}
          </div>

          {/* Metric Definitions */}
          <div className="rounded-md border border-[var(--sl-border)] bg-[var(--sl-surface)] p-3 space-y-2">
            <div className="text-xs font-semibold text-[var(--sl-ink-muted)]">
              {t('playground.resultMetricDefinitions')}
            </div>
            {metricDefinitionEntries.length === 0 ? (
              <div className="text-xs font-mono text-[var(--sl-ink-subtle)]">
                {t('common.none')}
              </div>
            ) : (
              <div className="space-y-1.5">
                {metricDefinitionEntries.map(([metricName, expr]) => (
                  <div
                    key={metricName}
                    className="text-xs font-mono flex flex-wrap items-baseline gap-2"
                  >
                    <span className="font-semibold text-[var(--sl-ink)]">
                      {metricName}:
                    </span>
                    <span className="text-[var(--sl-ink-muted)] break-all">{expr}</span>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      </div>

      {/* Compiled SQL Pane */}
      <div className="p-4 space-y-2">
        <div className="flex items-center justify-between gap-2">
          <div className="flex items-center gap-1.5 text-xs font-semibold text-[var(--sl-ink-muted)]">
            <Terminal className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
            <span>{t('playground.resultCompiledSql')}</span>
          </div>

          {isSqlVisible && compiledSql && (
            <button
              type="button"
              onClick={() => void handleCopySql(compiledSql)}
              className="inline-flex items-center gap-1 px-2.5 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] text-[11px] font-mono text-[var(--sl-ink)]"
            >
              {copiedSql ? (
                <Check className="w-3 h-3 text-[var(--sl-emerald)]" />
              ) : (
                <Copy className="w-3 h-3" />
              )}
              <span>
                {copiedSql ? t('common.copied') : t('playground.resultCopySql')}
              </span>
            </button>
          )}
        </div>

        {isSqlVisible && compiledSql ? (
          <div
            data-testid="compiled-sql-viewer"
            className="rounded-md overflow-hidden border border-[var(--sl-border-strong)]"
          >
            <CodeMirror
              value={compiledSql}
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
            data-testid="compiled-sql-redacted-banner"
            className="rounded-md border border-[var(--sl-amber)]/35 bg-[var(--sl-amber-soft)] p-3 flex items-start gap-2.5 text-xs"
          >
            <Lock className="w-4 h-4 text-[var(--sl-amber)] shrink-0 mt-0.5" />
            <div>
              <div className="font-semibold text-[var(--sl-amber)]">
                {t('playground.resultSqlRedactedTitle')}
              </div>
              <p className="mt-0.5 text-[var(--sl-ink-muted)]">
                {t('playground.resultSqlRedactedDesc')}
              </p>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
