import {
  AlertCircle,
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  Copy,
  Loader2,
  RotateCcw,
  Sparkles,
} from 'lucide-react';
import { useEffect, useState } from 'react';
import { QueryResultPanel } from '../playground/QueryResultPanel';
import { useAuth } from '../../lib/auth';
import { useI18n } from '../../lib/i18n';
import { AgentChart } from './AgentChart';
import { AgentRunTrace, formatDuration } from './AgentRunTrace';
import { MarkdownAnswer } from './MarkdownAnswer';
import type { TurnView } from './turnView';

const STATUS_KEY = {
  completed: 'playground.askStatusCompleted',
  iteration_limit: 'playground.askStatusIterationLimit',
  deadline_exceeded: 'playground.askStatusDeadlineExceeded',
  failed: 'playground.askStatusFailed',
} as const;

const GOVERNANCE_KEY = {
  verified: 'playground.askGovernanceVerified',
  unverified: 'playground.askGovernanceUnverified',
  mixed: 'playground.askGovernanceMixed',
  none: 'playground.askGovernanceNone',
} as const;

/** Copies the answer's Markdown source and confirms for a moment; clipboard failures are silent. */
function CopyAnswerButton({ text }: { text: string }) {
  const { t } = useI18n();
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    if (!copied) return;
    const timer = setTimeout(() => setCopied(false), 1500);
    return () => clearTimeout(timer);
  }, [copied]);

  async function handleCopy() {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
    } catch {
      // ignore clipboard errors in headless environments
    }
  }

  return (
    <button
      type="button"
      onClick={() => void handleCopy()}
      title={copied ? t('common.copied') : t('agent.copyAnswer')}
      aria-label={t('agent.copyAnswer')}
      className={`rounded p-1 hover:bg-[var(--sl-bg)] ${copied ? 'text-[var(--sl-emerald)]' : 'text-[var(--sl-ink-subtle)] hover:text-[var(--sl-accent)]'}`}
      data-testid="agent-turn-copy"
    >
      {copied ? <Check className="w-3.5 h-3.5" /> : <Copy className="w-3.5 h-3.5" />}
    </button>
  );
}

/** One question (user, right) and its answer (agent, left); details expand inline beneath the answer. */
export function TurnCard({ view, onRunAgain }: { view: TurnView; onRunAgain?: (question: string) => void }) {
  const { t } = useI18n();
  const { caller } = useAuth();
  const [expanded, setExpanded] = useState(false);

  const governanceClass =
    view.governance === 'verified'
      ? 'bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)]'
      : view.governance === 'none'
        ? 'bg-[var(--sl-bg)] text-[var(--sl-ink-muted)]'
        : 'bg-[var(--sl-amber-soft)] text-[var(--sl-amber)]';
  const statusClass =
    view.status === 'completed'
      ? 'bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)]'
      : view.status === 'failed'
        ? 'bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)]'
        : 'bg-[var(--sl-amber-soft)] text-[var(--sl-amber)]';
  const showDetails = expanded || view.running;
  const lastEvent = view.running ? view.traceRows[view.traceRows.length - 1] : undefined;
  const waitingForModel = view.running && lastEvent?.result !== undefined;

  return (
    <li className="space-y-3" data-testid="agent-turn" data-status={view.status ?? 'running'}>
      <div className="flex justify-end">
        <div className="max-w-[85%] rounded-lg rounded-tr-sm border border-[var(--sl-accent)]/30 bg-[var(--sl-accent-soft)] px-3.5 py-2.5 text-sm text-[var(--sl-ink)] whitespace-pre-wrap break-words" data-testid="agent-turn-question">
          <span className="mb-1 block text-[10px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">{t('agent.you')}</span>
          {view.question}
        </div>
      </div>

      <div className="max-w-[92%] space-y-2.5" data-testid="agent-turn-answer">
        <div className="flex items-center gap-2 text-[10px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
          <Sparkles className="w-3 h-3 text-[var(--sl-accent)]" />
          <span>{t('agent.agent')}</span>
          {view.running && (
            <span className="ml-1 inline-flex items-center gap-1 normal-case tracking-normal text-[var(--sl-accent)]" data-testid="agent-ask-running">
              <Loader2 className="w-3 h-3 animate-spin" />
              {waitingForModel ? t('playground.askWaitingForModel') : t('playground.askRunning')}
            </span>
          )}
          {!view.running && (
            <div className="ml-auto flex items-center gap-1.5">
              {view.answer !== null && <CopyAnswerButton text={view.answer} />}
              {view.status && (
                <span className={`rounded px-1.5 py-0.5 font-semibold normal-case tracking-normal ${statusClass}`} data-testid="agent-ask-status">
                  {t(STATUS_KEY[view.status])}
                </span>
              )}
            </div>
          )}
        </div>

        {!view.running && view.answer === null && (
          <div
            className="text-sm text-[var(--sl-ink-muted)] italic"
            data-testid="agent-ask-answer-text"
          >
            {t('playground.askEmptyAnswer')}
          </div>
        )}

        {view.answer !== null && (
          <>
            {view.lastExecution && <AgentChart result={view.lastExecution.result} />}
            <div className="rounded-lg border border-[var(--sl-border)] bg-[var(--sl-surface)] px-3.5 py-2.5">
              {view.governance !== 'none' && (
                <span className={`mb-2 inline-block rounded px-2 py-0.5 text-[11px] font-medium ${governanceClass}`} data-testid="agent-ask-governance">
                  {t(GOVERNANCE_KEY[view.governance])}
                </span>
              )}
              <div data-testid="agent-ask-answer-text">
                <MarkdownAnswer markdown={view.answer} />
              </div>
            </div>
            {!view.running && onRunAgain && (
              <button
                type="button"
                onClick={() => onRunAgain(view.question)}
                className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] text-[var(--sl-ink-muted)] hover:text-[var(--sl-accent)]"
                data-testid="agent-turn-run-again"
              >
                <RotateCcw className="w-3 h-3" />
                {t('agent.runAgain')}
              </button>
            )}
          </>
        )}

        {showDetails && (
          <div className="space-y-2.5" data-testid="agent-turn-details">
            {view.traceRows.length > 0 && <AgentRunTrace rows={view.traceRows} />}

            {view.status && view.status !== 'completed' && view.error && (
              <div className="flex items-start gap-2 rounded-md bg-[var(--sl-amber-soft)] p-2 text-[var(--sl-amber)]" data-testid="agent-ask-terminal-error">
                <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                <div>
                  <span className="font-mono font-semibold">{view.error.error_code}</span>
                  <p className="text-[var(--sl-ink)]">{view.error.message}</p>
                  {view.error.suggested_fix && <p className="text-[var(--sl-ink-muted)]">{view.error.suggested_fix}</p>}
                </div>
              </div>
            )}

            {!view.running && (view.llmTurns !== null || view.usage) && (
              <dl className="grid grid-cols-2 gap-x-4 gap-y-1 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] p-2.5 text-xs sm:grid-cols-4" data-testid="agent-ask-summary">
                <div>
                  <dt className="text-[var(--sl-ink-subtle)]">{t('playground.askTurns')}</dt>
                  <dd className="font-mono text-[var(--sl-ink)]">{view.llmTurns ?? '—'}</dd>
                </div>
                <div>
                  <dt className="text-[var(--sl-ink-subtle)]">{t('playground.askDuration')}</dt>
                  <dd className="inline-flex items-center gap-1 font-mono text-[var(--sl-ink)]">
                    <Clock className="w-3 h-3 text-[var(--sl-ink-subtle)]" />
                    {view.durationMs !== null ? formatDuration(view.durationMs) : '—'}
                  </dd>
                </div>
                <div>
                  <dt className="text-[var(--sl-ink-subtle)]">{t('playground.askTokens')}</dt>
                  <dd className="font-mono text-[var(--sl-ink)]">{view.usage?.total_tokens ?? '—'}</dd>
                </div>
                <div>
                  <dt className="text-[var(--sl-ink-subtle)]">{t('playground.askLlmCalls')}</dt>
                  <dd className="font-mono text-[var(--sl-ink)]">{view.usage?.llm_calls ?? '—'}</dd>
                </div>
              </dl>
            )}

            {!view.running && view.lastExecution && (
              <QueryResultPanel
                result={view.lastExecution.kind === 'governed' ? view.lastExecution.result : null}
                exploratoryResult={view.lastExecution.kind === 'exploratory' ? view.lastExecution.result : null}
                error={null}
                isLoading={false}
                canViewCompiledSql={Boolean(caller?.can_view_compiled_sql)}
              />
            )}
          </div>
        )}

        {!view.running && (
          <button
            type="button"
            onClick={() => setExpanded((prev) => !prev)}
            aria-expanded={expanded}
            data-testid="agent-turn-details-toggle"
            className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] text-[var(--sl-ink-muted)] hover:text-[var(--sl-accent)]"
          >
            {expanded ? <ChevronDown className="w-3 h-3" /> : <ChevronRight className="w-3 h-3" />}
            {t('agent.details')}
            {view.traceRows.length > 0 && <span className="font-mono">· {view.traceRows.length}</span>}
            {view.durationMs !== null && <span className="font-mono">· {formatDuration(view.durationMs)}</span>}
          </button>
        )}

        {view.notSaved && (
          <p className="inline-flex items-center gap-1.5 text-[11px] text-[var(--sl-amber)]" data-testid="agent-turn-not-saved">
            <AlertCircle className="w-3.5 h-3.5" />
            {t('agent.turnNotSaved')}
          </p>
        )}
      </div>
    </li>
  );
}
