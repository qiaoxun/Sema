import { useQueryClient } from '@tanstack/react-query';
import { MessageSquare } from 'lucide-react';
import { useEffect, useMemo, useRef, useState } from 'react';
import { ChatComposer, type ComposerInput } from '../components/agent/ChatComposer';
import { ConversationList } from '../components/agent/ConversationList';
import { TurnCard } from '../components/agent/TurnCard';
import { liveTurnView, storedTurnView } from '../components/agent/turnView';
import {
  conversationKeys,
  deleteConversation,
  streamAgentAsk,
  useConversationListQuery,
  useConversationQuery,
  useCreateConversationMutation,
  useDeleteConversationMutation,
  type AgentRunEvent,
  type AgentRunFinishedEvent,
} from '../lib/agentApi';
import { ApiError } from '../lib/api';
import { useI18n } from '../lib/i18n';

interface LiveTurn {
  question: string;
  events: AgentRunEvent[];
  finished: AgentRunFinishedEvent | null;
}

/** Ask the Agent: the caller's conversations on the left, the selected thread and composer on the right. */
export function AskAgentPage() {
  const { t } = useI18n();
  const queryClient = useQueryClient();
  const [activeId, setActiveId] = useState<string | null>(null);
  const [live, setLive] = useState<LiveTurn | null>(null);
  const [isRunning, setIsRunning] = useState(false);
  const [error, setError] = useState<ApiError | Error | null>(null);
  const [draft, setDraft] = useState<{ text: string; nonce: number } | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const bottomRef = useRef<HTMLDivElement | null>(null);

  const listQuery = useConversationListQuery();
  const threadQuery = useConversationQuery(activeId);
  const createMutation = useCreateConversationMutation();
  const deleteMutation = useDeleteConversationMutation();

  const storedTurns = useMemo(() => (threadQuery.data?.turns ?? []).map(storedTurnView), [threadQuery.data]);
  // The live turn steps aside as soon as the refetched thread contains its saved copy.
  const savedTurnLoaded =
    live?.finished?.conversation_seq != null &&
    (threadQuery.data?.turns ?? []).some((turn) => turn.seq === live.finished?.conversation_seq);
  const liveVisible = live !== null && !savedTurnLoaded;
  const liveView = useMemo(() => (live ? liveTurnView(live.question, live.events, live.finished) : null), [live]);

  function selectConversation(id: string | null) {
    if (isRunning) abortRef.current?.abort();
    setError(null);
    setActiveId(id);
    setLive(null);
  }

  useEffect(() => {
    if (bottomRef.current && typeof bottomRef.current.scrollIntoView === 'function') {
      bottomRef.current.scrollIntoView({ block: 'end' });
    }
  }, [storedTurns.length, live?.events.length, liveVisible]);

  async function handleAsk(input: ComposerInput) {
    if (isRunning) return;
    setError(null);
    setIsRunning(true);
    const controller = new AbortController();
    abortRef.current = controller;
    setLive({ question: input.question, events: [], finished: null });
    let conversationId = activeId;
    let createdId: string | null = null;
    try {
      if (!conversationId) {
        // The conversation is created on the first question so the list never fills with empty threads.
        const created = await createMutation.mutateAsync();
        conversationId = created.id;
        createdId = created.id;
        setActiveId(conversationId);
      }
      const finished = await streamAgentAsk(
        { question: input.question, dry_run: input.dryRun, domain: input.domain, conversation_id: conversationId },
        (event) => setLive((prev) => (prev ? { ...prev, events: [...prev.events, event] } : prev)),
        controller.signal,
      );
      setLive((prev) => (prev ? { ...prev, finished } : prev));
    } catch (err) {
      setLive(null);
      if (createdId !== null) {
        // The run never started, so the freshly created conversation would stay empty: remove it again.
        setActiveId((current) => (current === createdId ? null : current));
        void deleteConversation(createdId)
          .catch(() => undefined)
          .then(() => queryClient.invalidateQueries({ queryKey: conversationKeys.list() }));
      }
      if (err instanceof DOMException && err.name === 'AbortError') return;
      setError(err instanceof Error ? err : new Error(String(err)));
      if (err instanceof ApiError && err.errorCode === 'CONVERSATION_NOT_FOUND') {
        // Deleted or pruned elsewhere while it was open: start over instead of failing forever.
        setActiveId(null);
      }
    } finally {
      setIsRunning(false);
      abortRef.current = null;
      void queryClient.invalidateQueries({ queryKey: conversationKeys.all });
    }
  }

  async function handleDelete(id: string) {
    setError(null);
    try {
      await deleteMutation.mutateAsync(id);
    } catch (err) {
      setError(err instanceof Error ? err : new Error(String(err)));
      return;
    }
    queryClient.removeQueries({ queryKey: conversationKeys.detail(id) });
    void queryClient.invalidateQueries({ queryKey: conversationKeys.list() });
    if (id === activeId) {
      if (isRunning) abortRef.current?.abort();
      setActiveId(null);
      setLive(null);
    }
  }

  const activeConversation = threadQuery.data;
  const listError = listQuery.isError ? (listQuery.error instanceof Error ? listQuery.error.message : String(listQuery.error)) : null;

  return (
    <div className="space-y-4" data-testid="ask-agent-page">
      <div className="grid grid-cols-1 lg:grid-cols-[260px_minmax(0,1fr)] gap-5 items-start">
        <ConversationList
          conversations={listQuery.data?.items ?? []}
          activeId={activeId}
          isLoading={listQuery.isLoading}
          error={listError}
          onSelect={selectConversation}
          onNew={() => selectConversation(null)}
          onDelete={handleDelete}
        />

        <section
          className="sl-card rounded-lg overflow-hidden flex flex-col min-h-[60vh] lg:min-h-[calc(100vh-9.5rem)]"
          data-testid="agent-thread"
          aria-busy={isRunning}
        >
          <header className="px-4 py-2.5 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex items-center gap-2 min-w-0">
            <h2 className="text-sm font-semibold text-[var(--sl-ink)] truncate">
              {activeId ? activeConversation?.title || t('agent.untitled') : t('agent.emptyTitle')}
            </h2>
            {activeId && activeConversation && (
              <span className="font-mono text-[10px] text-[var(--sl-ink-subtle)] shrink-0">
                {t('agent.turnCount').replace('{count}', String(activeConversation.turn_count))}
              </span>
            )}
          </header>

          <div className="flex-1 p-4 space-y-5 overflow-y-auto">
            {activeId && threadQuery.isLoading && (
              <p className="text-xs text-[var(--sl-ink-subtle)]" data-testid="agent-thread-loading">
                {t('agent.loadingConversation')}
              </p>
            )}
            {activeId && threadQuery.isError && (
              <p className="text-xs text-[var(--sl-crimson)]" data-testid="agent-thread-error">
                {threadQuery.error instanceof Error ? threadQuery.error.message : String(threadQuery.error)}
              </p>
            )}
            {!activeId && (
              <div className="h-full min-h-[16rem] flex flex-col items-center justify-center gap-2 text-center" data-testid="agent-thread-empty">
                <MessageSquare className="w-8 h-8 text-[var(--sl-ink-subtle)]" />
                <p className="text-sm font-medium text-[var(--sl-ink)]">{t('agent.emptyTitle')}</p>
                <p className="max-w-md text-xs text-[var(--sl-ink-muted)]">
                  {t('agent.emptyHint')} {t('playground.askDescription')}
                </p>
              </div>
            )}
            {activeId && !threadQuery.isLoading && !threadQuery.isError && storedTurns.length === 0 && !liveVisible && (
              <p className="text-xs text-[var(--sl-ink-subtle)]">{t('agent.emptyHint')}</p>
            )}
            {(storedTurns.length > 0 || liveVisible) && (
              <ol className="space-y-6">
                {storedTurns.map((view) => (
                  <TurnCard
                    key={view.key}
                    view={view}
                    onRunAgain={isRunning ? undefined : (question) => setDraft({ text: question, nonce: Date.now() })}
                  />
                ))}
                {liveVisible && liveView && <TurnCard key="live" view={liveView} />}
              </ol>
            )}
            <div ref={bottomRef} />
          </div>

          <div className="sticky bottom-0 border-t border-[var(--sl-border)] bg-[var(--sl-surface)] p-3">
            <ChatComposer
              isRunning={isRunning}
              error={error}
              draft={draft?.text ?? ''}
              draftNonce={draft?.nonce ?? 0}
              onSubmit={handleAsk}
              onStop={() => abortRef.current?.abort()}
            />
          </div>
        </section>
      </div>
    </div>
  );
}

export default AskAgentPage;
