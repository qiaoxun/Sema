import { AlertCircle, AlertTriangle, CheckCircle2, Clock, Loader2, Sparkles, Square } from 'lucide-react';
import { useMemo, useRef, useState, type FormEvent } from 'react';
import { QueryResultPanel } from '../playground/QueryResultPanel';
import {
  streamAgentAsk,
  type AgentAnswerEvent,
  type AgentRunEvent,
  type AgentRunFinishedEvent,
  type AgentRunStatus,
  type AgentToolCallEvent,
  type AgentToolResultEvent,
  type GovernanceStatus,
} from '../../lib/agentApi';
import { ApiError, type ExecuteExploratoryQueryResponse, type ExecuteSemanticQueryResponse } from '../../lib/api';
import { useAuth } from '../../lib/auth';
import { useI18n } from '../../lib/i18n';

const MAX_ARGS_PREVIEW_CHARS = 240;

type LastExecution =
  | { kind: 'governed'; result: ExecuteSemanticQueryResponse }
  | { kind: 'exploratory'; result: ExecuteExploratoryQueryResponse };

interface TraceRow {
  key: string;
  turn: number;
  call: AgentToolCallEvent;
  result: AgentToolResultEvent | null;
}

function formatDuration(ms: number): string {
  return ms < 1000 ? `${ms}ms` : `${(ms / 1000).toFixed(2)}s`;
}

function compactJson(value: unknown): string {
  try {
    const text = JSON.stringify(value);
    return text.length > MAX_ARGS_PREVIEW_CHARS ? `${text.slice(0, MAX_ARGS_PREVIEW_CHARS)}…` : text;
  } catch {
    return String(value);
  }
}

function asExecutionResult(event: AgentToolResultEvent): LastExecution | null {
  if (event.status !== 'success' || !event.result) return null;
  if (event.tool === 'execute_semantic_query') {
    return { kind: 'governed', result: event.result as unknown as ExecuteSemanticQueryResponse };
  }
  if (event.tool === 'execute_exploratory_query') {
    return { kind: 'exploratory', result: event.result as unknown as ExecuteExploratoryQueryResponse };
  }
  return null;
}

export interface AgentAskPanelProps {
  /** Optional domain pre-selected elsewhere in the Playground. */
  initialDomain?: string | null;
}

export function AgentAskPanel({ initialDomain = null }: AgentAskPanelProps) {
  const { t } = useI18n();
  const { caller } = useAuth();
  const [question, setQuestion] = useState('');
  const [domain, setDomain] = useState(initialDomain ?? '');
  const [planOnly, setPlanOnly] = useState(false);
  const [events, setEvents] = useState<AgentRunEvent[]>([]);
  const [finished, setFinished] = useState<AgentRunFinishedEvent | null>(null);
  const [isRunning, setIsRunning] = useState(false);
  const [error, setError] = useState<ApiError | Error | null>(null);
  const abortRef = useRef<AbortController | null>(null);

  const traceRows = useMemo<TraceRow[]>(() => {
    const rows: TraceRow[] = [];
    for (const event of events) {
      if (event.event === 'tool_call') {
        rows.push({ key: event.call_id, turn: event.turn, call: event, result: null });
      } else if (event.event === 'tool_result') {
        const row = rows.find((item) => item.key === event.call_id);
        if (row) {
          row.result = event;
        } else {
          rows.push({
            key: event.call_id,
            turn: event.turn,
            call: { event: 'tool_call', turn: event.turn, call_id: event.call_id, tool: event.tool, arguments: {} },
            result: event,
          });
        }
      }
    }
    return rows;
  }, [events]);

  const answer = useMemo<AgentAnswerEvent | null>(
    () => [...events].reverse().find((event): event is AgentAnswerEvent => event.event === 'answer') ?? null,
    [events],
  );

  const lastExecution = useMemo<LastExecution | null>(() => {
    let found: LastExecution | null = null;
    for (const event of events) {
      if (event.event === 'tool_result') {
        const candidate = asExecutionResult(event);
        if (candidate) found = candidate;
      }
    }
    return found;
  }, [events]);

  const governance: GovernanceStatus = finished?.governance_status ?? answer?.governance_status ?? 'none';
  const isWaitingForModel = isRunning && events.length > 0 && events[events.length - 1].event !== 'run_started';

  function reset() {
    setEvents([]);
    setFinished(null);
    setError(null);
  }

  async function handleSubmit(event: FormEvent) {
    event.preventDefault();
    const trimmed = question.trim();
    if (!trimmed || isRunning) return;
    reset();
    setIsRunning(true);
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      const terminal = await streamAgentAsk(
        { question: trimmed, dry_run: planOnly, domain: domain.trim() || null },
        (runEvent) => setEvents((prev) => [...prev, runEvent]),
        controller.signal,
      );
      setFinished(terminal);
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') return;
      setError(err instanceof Error ? err : new Error(String(err)));
    } finally {
      setIsRunning(false);
      abortRef.current = null;
    }
  }

  function handleStop() {
    abortRef.current?.abort();
  }

  const statusLabel: Record<AgentRunStatus, string> = {
    completed: t('playground.askStatusCompleted'),
    iteration_limit: t('playground.askStatusIterationLimit'),
    deadline_exceeded: t('playground.askStatusDeadlineExceeded'),
    failed: t('playground.askStatusFailed'),
  };

  const governanceLabel: Record<GovernanceStatus, string> = {
    verified: t('playground.askGovernanceVerified'),
    unverified: t('playground.askGovernanceUnverified'),
    mixed: t('playground.askGovernanceMixed'),
    none: t('playground.askGovernanceNone'),
  };

  const governanceClass =
    governance === 'verified'
      ? 'bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)]'
      : governance === 'none'
        ? 'bg-[var(--sl-bg)] text-[var(--sl-ink-muted)]'
        : 'bg-[var(--sl-amber-soft)] text-[var(--sl-amber)]';

  const notConfigured = error instanceof ApiError && error.errorCode === 'AGENT_NOT_CONFIGURED';

  return (
    <div className="space-y-5" data-testid="agent-ask-panel">
      <form
        onSubmit={handleSubmit}
        className="sl-card rounded-lg overflow-hidden"
        data-testid="agent-ask-form"
      >
        <div className="px-4 py-3 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex items-center gap-2">
          <Sparkles className="w-4 h-4 text-[var(--sl-accent)]" />
          <h3 className="text-sm font-semibold text-[var(--sl-ink)]">{t('playground.askTitle')}</h3>
        </div>
        <div className="p-4 space-y-3">
          <p className="text-xs text-[var(--sl-ink-muted)] leading-relaxed">{t('playground.askDescription')}</p>
          <label className="block">
            <span className="mb-1 block text-[11px] font-medium uppercase tracking-wide text-[var(--sl-ink-subtle)]">
              {t('playground.askQuestionLabel')}
            </span>
            <textarea
              data-testid="agent-ask-question"
              value={question}
              onChange={(e) => setQuestion(e.target.value)}
              onKeyDown={(e) => {
                if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
                  void handleSubmit(e);
                }
              }}
              rows={3}
              maxLength={2000}
              placeholder={t('playground.askQuestionPlaceholder')}
              className="w-full rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-3 py-2 text-sm text-[var(--sl-ink)] placeholder:text-[var(--sl-ink-subtle)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
            />
          </label>
          <div className="flex flex-wrap items-end gap-3">
            <label className="block min-w-[12rem] flex-1">
              <span className="mb-1 block text-[11px] font-medium uppercase tracking-wide text-[var(--sl-ink-subtle)]">
                {t('playground.askDomainLabel')}
              </span>
              <input
                data-testid="agent-ask-domain"
                type="text"
                value={domain}
                onChange={(e) => setDomain(e.target.value)}
                placeholder="sales"
                className="w-full rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-3 py-1.5 text-xs text-[var(--sl-ink)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
              />
            </label>
            <label className="inline-flex items-center gap-2 text-xs text-[var(--sl-ink-muted)]">
              <input
                data-testid="agent-ask-plan-only"
                type="checkbox"
                checked={planOnly}
                onChange={(e) => setPlanOnly(e.target.checked)}
                className="accent-[var(--sl-accent)]"
              />
              {t('playground.askPlanOnly')}
            </label>
            {isRunning ? (
              <button
                type="button"
                data-testid="agent-ask-stop"
                onClick={handleStop}
                className="inline-flex items-center gap-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-3 py-1.5 text-xs font-medium text-[var(--sl-ink)] hover:border-[var(--sl-crimson)] hover:text-[var(--sl-crimson)]"
              >
                <Square className="w-3 h-3" />
                {t('playground.askStop')}
              </button>
            ) : (
              <button
                type="submit"
                data-testid="agent-ask-submit"
                disabled={!question.trim()}
                className="inline-flex items-center gap-1.5 rounded-md bg-[var(--sl-accent)] px-3 py-1.5 text-xs font-medium text-white hover:bg-[var(--sl-accent-hover)] disabled:opacity-50 disabled:cursor-not-allowed dark:text-[#0C1014]"
              >
                <Sparkles className="w-3.5 h-3.5" />
                {t('playground.askSubmit')}
              </button>
            )}
          </div>
        </div>
      </form>

      {error && (
        <div
          className="sl-card rounded-lg border border-[var(--sl-crimson)]/40 p-4 text-xs space-y-1"
          data-testid="agent-ask-error"
        >
          <div className="flex items-center gap-2 text-[var(--sl-crimson)] font-semibold">
            <AlertCircle className="w-4 h-4" />
            <span>{error instanceof ApiError ? error.errorCode : 'REQUEST_ERROR'}</span>
          </div>
          <p className="text-sm text-[var(--sl-ink)]">
            {notConfigured ? t('playground.askNotConfigured') : error.message}
          </p>
          {error instanceof ApiError && error.suggestedFix && !notConfigured && (
            <p className="text-[var(--sl-ink-muted)]">{error.suggestedFix}</p>
          )}
        </div>
      )}

      <section className="sl-card rounded-lg overflow-hidden" data-testid="agent-ask-trace">
        <div className="px-4 py-3 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex items-center justify-between gap-2">
          <h3 className="text-sm font-semibold text-[var(--sl-ink)]">{t('playground.askTraceTitle')}</h3>
          {isRunning && (
            <span className="inline-flex items-center gap-1.5 font-mono text-[10px] text-[var(--sl-accent)]" data-testid="agent-ask-running">
              <Loader2 className="w-3 h-3 animate-spin" />
              {isWaitingForModel ? t('playground.askWaitingForModel') : t('playground.askRunning')}
            </span>
          )}
        </div>
        <div className="p-3">
          {traceRows.length === 0 && !isRunning ? (
            <p className="text-xs text-[var(--sl-ink-subtle)]">{t('playground.askTraceEmpty')}</p>
          ) : (
            <ol className="space-y-1.5" data-testid="agent-ask-trace-list">
              {traceRows.map((row) => {
                const failed = row.result?.status === 'error';
                return (
                  <li
                    key={row.key}
                    className="rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] px-3 py-2 text-xs"
                    data-testid="agent-ask-trace-row"
                    data-tool={row.call.tool}
                    data-status={row.result?.status ?? 'pending'}
                  >
                    <div className="flex items-center gap-2 min-w-0">
                      <span className="font-mono text-[10px] px-1.5 py-0.5 rounded bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] shrink-0">
                        T{row.turn}
                      </span>
                      <span className="font-mono font-medium text-[var(--sl-ink)] truncate">{row.call.tool}</span>
                      <span className="ml-auto inline-flex items-center gap-1 shrink-0">
                        {row.result === null && <Loader2 className="w-3 h-3 animate-spin text-[var(--sl-ink-subtle)]" />}
                        {row.result?.status === 'success' && <CheckCircle2 className="w-3.5 h-3.5 text-[var(--sl-emerald)]" />}
                        {failed && <AlertCircle className="w-3.5 h-3.5 text-[var(--sl-crimson)]" />}
                        {row.result && (
                          <span className="font-mono text-[10px] text-[var(--sl-ink-muted)]">{formatDuration(row.result.duration_ms)}</span>
                        )}
                      </span>
                    </div>
                    {Object.keys(row.call.arguments).length > 0 && (
                      <pre className="mt-1 overflow-hidden text-ellipsis whitespace-nowrap font-mono text-[10px] text-[var(--sl-ink-muted)]" data-testid="agent-ask-trace-args">
                        {compactJson(row.call.arguments)}
                      </pre>
                    )}
                    {failed && row.result?.result && (
                      <div className="mt-1 text-[var(--sl-crimson)]" data-testid="agent-ask-trace-error">
                        <span className="font-mono font-semibold">{row.result.error_code}</span>
                        {typeof row.result.result.message === 'string' && <span className="ml-2 text-[var(--sl-ink)]">{row.result.result.message}</span>}
                        {typeof row.result.result.suggested_fix === 'string' && row.result.result.suggested_fix && (
                          <p className="mt-0.5 text-[var(--sl-ink-muted)]">{row.result.result.suggested_fix}</p>
                        )}
                      </div>
                    )}
                  </li>
                );
              })}
            </ol>
          )}
        </div>
      </section>

      {(answer || finished) && (
        <section className="sl-card rounded-lg overflow-hidden" data-testid="agent-ask-answer">
          <div className="px-4 py-3 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex items-center justify-between gap-2">
            <h3 className="text-sm font-semibold text-[var(--sl-ink)]">{t('playground.askAnswerTitle')}</h3>
            {governance !== 'none' && (
              <span className={`rounded px-2 py-0.5 text-[11px] font-medium ${governanceClass}`} data-testid="agent-ask-governance">
                {governanceLabel[governance]}
              </span>
            )}
          </div>
          <div className="p-4 text-sm text-[var(--sl-ink)] whitespace-pre-wrap break-words" data-testid="agent-ask-answer-text">
            {answer?.text || t('playground.askEmptyAnswer')}
          </div>
        </section>
      )}

      {finished && (
        <section className="sl-card rounded-lg p-4 text-xs" data-testid="agent-ask-summary">
          <h3 className="mb-2 text-sm font-semibold text-[var(--sl-ink)]">{t('playground.askSummaryTitle')}</h3>
          <dl className="grid grid-cols-2 gap-x-4 gap-y-1 sm:grid-cols-5">
            <div>
              <dt className="text-[var(--sl-ink-subtle)]">Status</dt>
              <dd
                className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 font-mono font-semibold ${
                  finished.status === 'completed'
                    ? 'bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)]'
                    : finished.status === 'failed'
                      ? 'bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)]'
                      : 'bg-[var(--sl-amber-soft)] text-[var(--sl-amber)]'
                }`}
                data-testid="agent-ask-status"
              >
                {statusLabel[finished.status]}
              </dd>
            </div>
            <div>
              <dt className="text-[var(--sl-ink-subtle)]">{t('playground.askTurns')}</dt>
              <dd className="font-mono text-[var(--sl-ink)]">{finished.turns}</dd>
            </div>
            <div>
              <dt className="text-[var(--sl-ink-subtle)]">{t('playground.askDuration')}</dt>
              <dd className="inline-flex items-center gap-1 font-mono text-[var(--sl-ink)]">
                <Clock className="w-3 h-3 text-[var(--sl-ink-subtle)]" />
                {formatDuration(finished.duration_ms)}
              </dd>
            </div>
            <div>
              <dt className="text-[var(--sl-ink-subtle)]">{t('playground.askTokens')}</dt>
              <dd className="font-mono text-[var(--sl-ink)]">{finished.usage.total_tokens}</dd>
            </div>
            <div>
              <dt className="text-[var(--sl-ink-subtle)]">{t('playground.askLlmCalls')}</dt>
              <dd className="font-mono text-[var(--sl-ink)]">{finished.usage.llm_calls}</dd>
            </div>
          </dl>
          {finished.run_id && (
            <p className="mt-2 font-mono text-[10px] text-[var(--sl-ink-subtle)] break-all">
              run_id: {finished.run_id} · trace: {finished.trace_id}
            </p>
          )}
          {finished.error && (
            <div className="mt-3 flex items-start gap-2 rounded-md bg-[var(--sl-amber-soft)] p-2 text-[var(--sl-amber)]" data-testid="agent-ask-terminal-error">
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <div>
                <span className="font-mono font-semibold">{finished.error.error_code}</span>
                <p className="text-[var(--sl-ink)]">{finished.error.message}</p>
                {finished.error.suggested_fix && (
                  <p className="text-[var(--sl-ink-muted)]">{finished.error.suggested_fix}</p>
                )}
              </div>
            </div>
          )}
        </section>
      )}

      {lastExecution && (
        <QueryResultPanel
          result={lastExecution.kind === 'governed' ? lastExecution.result : null}
          exploratoryResult={lastExecution.kind === 'exploratory' ? lastExecution.result : null}
          error={null}
          isLoading={false}
          canViewCompiledSql={Boolean(caller?.can_view_compiled_sql)}
        />
      )}
    </div>
  );
}

export default AgentAskPanel;
