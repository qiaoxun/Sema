import { AlertCircle, Sparkles, Square } from 'lucide-react';
import { useEffect, useRef, useState, type FormEvent } from 'react';
import { ApiError } from '../../lib/api';
import { useI18n } from '../../lib/i18n';

export interface ComposerInput {
  question: string;
  domain: string | null;
  dryRun: boolean;
}

interface ChatComposerProps {
  isRunning: boolean;
  error: ApiError | Error | null;
  /** Prefilled question (e.g. "Run again"); draftNonce changes whenever a new draft is requested. */
  draft: string;
  draftNonce: number;
  onSubmit: (input: ComposerInput) => void;
  onStop: () => void;
}

/** Question form pinned to the bottom of the thread; pre-flight errors render above it. */
export function ChatComposer({ isRunning, error, draft, draftNonce, onSubmit, onStop }: ChatComposerProps) {
  const { t } = useI18n();
  const [question, setQuestion] = useState('');
  const [domain, setDomain] = useState('');
  const [planOnly, setPlanOnly] = useState(false);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);

  useEffect(() => {
    if (draftNonce === 0) return;
    setQuestion(draft);
    textareaRef.current?.focus();
    // draftNonce is the trigger; draft only changes together with it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draftNonce]);

  function handleSubmit(event: FormEvent) {
    event.preventDefault();
    const trimmed = question.trim();
    if (!trimmed || isRunning) return;
    onSubmit({ question: trimmed, domain: domain.trim() || null, dryRun: planOnly });
    setQuestion('');
  }

  const notConfigured = error instanceof ApiError && error.errorCode === 'AGENT_NOT_CONFIGURED';

  return (
    <div className="space-y-3" data-testid="agent-ask-form">
      {error && (
        <div
          role="alert"
          className="rounded-lg border border-[var(--sl-crimson)]/40 bg-[var(--sl-surface)] p-3 text-xs space-y-1"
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

      <form
        onSubmit={handleSubmit}
        className="sl-card rounded-lg p-3 space-y-2.5"
      >
        <textarea
          ref={textareaRef}
          data-testid="agent-ask-question"
          value={question}
          onChange={(e) => setQuestion(e.target.value)}
          onKeyDown={(e) => {
            if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
              void handleSubmit(e);
            }
          }}
          rows={2}
          maxLength={2000}
          placeholder={t('playground.askQuestionPlaceholder')}
          aria-label={t('playground.askQuestionLabel')}
          className="w-full resize-y rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-3 py-2 text-sm text-[var(--sl-ink)] placeholder:text-[var(--sl-ink-subtle)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
        />
        <div className="flex flex-wrap items-center gap-3">
          <label className="block min-w-[10rem] flex-1">
            <span className="sr-only">{t('playground.askDomainLabel')}</span>
            <input
              data-testid="agent-ask-domain"
              type="text"
              value={domain}
              onChange={(e) => setDomain(e.target.value)}
              placeholder={t('playground.askDomainLabel')}
              className="w-full rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-3 py-1.5 text-xs text-[var(--sl-ink)] placeholder:text-[var(--sl-ink-subtle)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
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
              onClick={onStop}
              className="ml-auto inline-flex items-center gap-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-3 py-1.5 text-xs font-medium text-[var(--sl-ink)] hover:border-[var(--sl-crimson)] hover:text-[var(--sl-crimson)]"
            >
              <Square className="w-3 h-3" />
              {t('playground.askStop')}
            </button>
          ) : (
            <button
              type="submit"
              data-testid="agent-ask-submit"
              disabled={!question.trim()}
              className="ml-auto inline-flex items-center gap-1.5 rounded-md bg-[var(--sl-accent)] px-3 py-1.5 text-xs font-medium text-white hover:bg-[var(--sl-accent-hover)] disabled:opacity-50 disabled:cursor-not-allowed dark:text-[#0C1014]"
            >
              <Sparkles className="w-3.5 h-3.5" />
              {t('playground.askSubmit')}
            </button>
          )}
        </div>
      </form>
    </div>
  );
}
