import { AlertCircle, CheckCircle2, Loader2 } from 'lucide-react';
import type { TraceRow } from './turnView';

const MAX_ARGS_PREVIEW_CHARS = 240;

export function formatDuration(ms: number): string {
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

/** Ordered tool-call trace; each row flips from pending to success/error as its result streams in. */
export function AgentRunTrace({ rows }: { rows: TraceRow[] }) {
  return (
    <ol className="space-y-1.5" data-testid="agent-ask-trace-list">
      {rows.map((row) => {
        const failed = row.result?.status === 'error';
        const message = row.result?.result?.message;
        const suggestedFix = row.result?.result?.suggested_fix;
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
                {typeof message === 'string' && <span className="ml-2 text-[var(--sl-ink)]">{message}</span>}
                {typeof suggestedFix === 'string' && suggestedFix && (
                  <p className="mt-0.5 text-[var(--sl-ink-muted)]">{suggestedFix}</p>
                )}
              </div>
            )}
          </li>
        );
      })}
    </ol>
  );
}
