import { AlertCircle, Loader2, MessageSquarePlus, Trash2 } from 'lucide-react';
import { useState } from 'react';
import type { AgentConversationSummary } from '../../lib/agentApi';
import { useI18n } from '../../lib/i18n';

interface ConversationListProps {
  conversations: AgentConversationSummary[];
  activeId: string | null;
  isLoading: boolean;
  error: string | null;
  onSelect: (id: string) => void;
  onNew: () => void;
  onDelete: (id: string) => void;
}

function formatTime(iso: string, locale: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '';
  return new Intl.DateTimeFormat(locale, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }).format(date);
}

/** The caller's conversations, newest first; delete asks for confirmation inline. */
export function ConversationList({
  conversations,
  activeId,
  isLoading,
  error,
  onSelect,
  onNew,
  onDelete,
}: ConversationListProps) {
  const { t, locale } = useI18n();
  const [confirmingId, setConfirmingId] = useState<string | null>(null);

  return (
    <aside className="sl-card rounded-lg overflow-hidden flex flex-col max-h-[70vh] lg:max-h-[calc(100vh-9.5rem)]" data-testid="agent-conversation-list">
      <div className="p-2.5 border-b border-[var(--sl-border)]">
        <button
          type="button"
          onClick={() => {
            setConfirmingId(null);
            onNew();
          }}
          className="w-full inline-flex items-center justify-center gap-1.5 rounded-md bg-[var(--sl-accent)] px-3 py-1.5 text-xs font-medium text-white hover:bg-[var(--sl-accent-hover)] dark:text-[#0C1014]"
          data-testid="agent-new-conversation"
        >
          <MessageSquarePlus className="w-3.5 h-3.5" />
          {t('agent.newConversation')}
        </button>
      </div>
      <div className="overflow-y-auto p-2 space-y-1">
        {isLoading && (
          <p className="inline-flex items-center gap-1.5 px-2 py-1.5 text-xs text-[var(--sl-ink-subtle)]" data-testid="agent-conversation-list-loading">
            <Loader2 className="w-3 h-3 animate-spin" />
            {t('agent.loadingConversations')}
          </p>
        )}
        {error && !isLoading && (
          <p className="inline-flex items-center gap-1.5 px-2 py-1.5 text-xs text-[var(--sl-crimson)]" data-testid="agent-conversation-list-error">
            <AlertCircle className="w-3 h-3" />
            {error}
          </p>
        )}
        {!isLoading && !error && conversations.length === 0 && (
          <p className="px-2 py-1.5 text-xs text-[var(--sl-ink-subtle)]" data-testid="agent-conversation-list-empty">
            {t('agent.conversationsEmpty')}
          </p>
        )}
        <ul className="space-y-0.5">
          {conversations.map((conversation) => {
            const active = conversation.id === activeId;
            const confirming = conversation.id === confirmingId;
            const when = formatTime(conversation.updated_at, locale);
            return (
              <li key={conversation.id}>
                {confirming ? (
                  <div className="rounded-md border border-[var(--sl-crimson)]/40 bg-[var(--sl-crimson-soft)] p-2 text-xs space-y-1.5" data-testid="agent-delete-confirm">
                    <p className="text-[var(--sl-ink)]">{t('agent.deleteConfirm').replace('{title}', conversation.title || t('agent.untitled'))}</p>
                    <div className="flex gap-1.5">
                      <button
                        type="button"
                        onClick={() => {
                          setConfirmingId(null);
                          onDelete(conversation.id);
                        }}
                        className="rounded bg-[var(--sl-crimson)] px-2 py-1 font-medium text-white"
                        data-testid="agent-delete-confirm-yes"
                      >
                        {t('agent.deleteConfirmYes')}
                      </button>
                      <button
                        type="button"
                        onClick={() => setConfirmingId(null)}
                        className="rounded border border-[var(--sl-border-strong)] px-2 py-1 text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]"
                        data-testid="agent-delete-confirm-no"
                      >
                        {t('agent.deleteConfirmNo')}
                      </button>
                    </div>
                  </div>
                ) : (
                  <div
                    className={`group flex items-center gap-1 rounded-md border transition-colors ${
                      active
                        ? 'border-[var(--sl-accent)]/30 bg-[var(--sl-accent-soft)]'
                        : 'border-transparent hover:bg-[var(--sl-bg)]'
                    }`}
                    data-testid="agent-conversation-item"
                    data-active={active ? 'true' : 'false'}
                  >
                    <button
                      type="button"
                      onClick={() => onSelect(conversation.id)}
                      className="min-w-0 flex-1 px-2 py-1.5 text-left"
                      data-testid="agent-conversation-select"
                    >
                      <div className={`truncate text-xs font-medium ${active ? 'text-[var(--sl-accent)]' : 'text-[var(--sl-ink)]'}`}>
                        {conversation.title || t('agent.untitled')}
                      </div>
                      <div className="font-mono text-[10px] text-[var(--sl-ink-subtle)]">
                        {t('agent.turnCount').replace('{count}', String(conversation.turn_count))}
                        {when ? ` · ${when}` : ''}
                      </div>
                    </button>
                    <button
                      type="button"
                      onClick={() => setConfirmingId(conversation.id)}
                      aria-label={t('agent.deleteConversation')}
                      title={t('agent.deleteConversation')}
                      className="p-1.5 text-[var(--sl-ink-subtle)] hover:text-[var(--sl-crimson)]"
                      data-testid="agent-delete-conversation"
                    >
                      <Trash2 className="w-3.5 h-3.5" />
                    </button>
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      </div>
    </aside>
  );
}
