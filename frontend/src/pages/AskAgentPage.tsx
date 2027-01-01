import { AgentAskPanel } from '../components/agent/AgentAskPanel';
import { useI18n } from '../lib/i18n';

export function AskAgentPage() {
  const { t } = useI18n();

  return (
    <div className="space-y-6" data-testid="ask-agent-page">
      <div>
        <h2 className="text-xl font-bold tracking-tight">{t('agent.title')}</h2>
        <p className="mt-1 text-sm text-[var(--sl-ink-muted)]">{t('agent.subtitle')}</p>
      </div>
      <div className="max-w-4xl">
        <AgentAskPanel />
      </div>
    </div>
  );
}

export default AskAgentPage;
