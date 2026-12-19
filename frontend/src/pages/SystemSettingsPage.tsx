import { useMemo, useState, type KeyboardEvent } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  Eye,
  EyeOff,
  History,
  Lock,
  RefreshCw,
  RotateCcw,
  Save,
  Search,
  Sparkles,
  X,
} from 'lucide-react';
import {
  ApiError,
  type SystemSettingsApplyMode,
  type SystemSettingsCategory,
  type SystemSettingsItem,
} from '../lib/api';
import {
  useSystemSettingsAuditQuery,
  useSystemSettingsQuery,
  useTestEmbeddingMutation,
  useUpdateSystemSettingsMutation,
} from '../lib/adminApi';
import { useI18n, type TranslationKey } from '../lib/i18n';

type SettingsTab = SystemSettingsCategory | 'history';

interface SecretDraftState {
  value: string;
  clear: boolean;
  visible: boolean;
}

const CATEGORY_TABS: { id: SettingsTab; labelKey: TranslationKey }[] = [
  { id: 'retrieval', labelKey: 'settings.tabRetrieval' },
  { id: 'auth', labelKey: 'settings.tabAuth' },
  { id: 'pools', labelKey: 'settings.tabPools' },
  { id: 'observability', labelKey: 'settings.tabObservability' },
  { id: 'mcp', labelKey: 'settings.tabMcp' },
  { id: 'boot', labelKey: 'settings.tabBoot' },
  { id: 'history', labelKey: 'settings.tabHistory' },
];

const CATEGORY_LABEL_MAP: Record<SystemSettingsCategory, TranslationKey> = {
  retrieval: 'settings.tabRetrieval',
  auth: 'settings.tabAuth',
  pools: 'settings.tabPools',
  observability: 'settings.tabObservability',
  mcp: 'settings.tabMcp',
  boot: 'settings.tabBoot',
};

function valuesEqual(a: unknown, b: unknown): boolean {
  if (Array.isArray(a) || Array.isArray(b)) {
    return JSON.stringify(a ?? []) === JSON.stringify(b ?? []);
  }
  return (a ?? null) === (b ?? null);
}

function formatEnvDefault(item: SystemSettingsItem, t: (k: TranslationKey) => string): string {
  if (item.secret) {
    return item.configured ? t('settings.badgeConfigured') : t('settings.badgeNotSet');
  }
  if (Array.isArray(item.env_default)) {
    return item.env_default.length > 0 ? item.env_default.join(', ') : '[]';
  }
  if (item.env_default === null || item.env_default === undefined) {
    return 'null';
  }
  if (typeof item.env_default === 'boolean') {
    return item.env_default ? t('settings.enabledLabel') : t('settings.disabledLabel');
  }
  return String(item.env_default);
}

function ApplyModeBadge({
  mode,
  restartPending,
  t,
}: {
  mode: SystemSettingsApplyMode;
  restartPending: boolean;
  t: (k: TranslationKey) => string;
}) {
  if (restartPending) {
    return (
      <span className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-mono uppercase bg-[var(--sl-amber)]/15 text-[var(--sl-amber)] border border-[var(--sl-amber)]/30">
        {t('settings.badgeRestartPending')}
      </span>
    );
  }
  if (mode === 'hot') {
    return (
      <span className="inline-flex items-center rounded px-1.5 py-0.5 text-[10px] font-mono uppercase bg-emerald-500/10 text-emerald-600 dark:text-emerald-400 border border-emerald-500/25">
        {t('settings.badgeHot')}
      </span>
    );
  }
  if (mode === 'restart_required') {
    return (
      <span className="inline-flex items-center rounded px-1.5 py-0.5 text-[10px] font-mono uppercase bg-sky-500/10 text-sky-600 dark:text-sky-400 border border-sky-500/25">
        {t('settings.badgeRestart')}
      </span>
    );
  }
  return (
    <span className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-mono uppercase bg-[var(--sl-bg)] text-[var(--sl-ink-subtle)] border border-[var(--sl-border)]">
      <Lock className="w-2.5 h-2.5" />
      {t('settings.badgeReadOnly')}
    </span>
  );
}

function StringListEditor({
  id,
  value,
  disabled,
  placeholder,
  removeLabel,
  onChange,
}: {
  id: string;
  value: string[];
  disabled: boolean;
  placeholder: string;
  removeLabel: string;
  onChange: (next: string[]) => void;
}) {
  const [draft, setDraft] = useState('');

  function commit(raw = draft) {
    if (disabled) return;
    const parts = raw
      .split(',')
      .map((item) => item.trim())
      .filter(Boolean);
    if (parts.length === 0) {
      setDraft('');
      return;
    }
    const next = [...value];
    for (const part of parts) {
      if (!next.includes(part)) next.push(part);
    }
    onChange(next);
    setDraft('');
  }

  function handleKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === 'Enter' || event.key === ',') {
      event.preventDefault();
      commit();
    } else if (event.key === 'Backspace' && !draft && value.length > 0 && !disabled) {
      onChange(value.slice(0, -1));
    }
  }

  return (
    <div
      className={`flex min-h-9 flex-wrap items-center gap-1.5 rounded-md border px-2 py-1 text-xs ${
        disabled
          ? 'border-[var(--sl-border)] bg-[var(--sl-bg)]/60 text-[var(--sl-ink-muted)]'
          : 'border-[var(--sl-border-strong)] bg-[var(--sl-bg)]'
      }`}
    >
      {value.map((item) => (
        <span
          key={item}
          className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 font-mono text-[11px] bg-[var(--sl-accent-soft)] text-[var(--sl-accent)]"
        >
          {item}
          {!disabled && (
            <button
              type="button"
              aria-label={`${removeLabel} ${item}`}
              onClick={() => onChange(value.filter((entry) => entry !== item))}
              className="hover:text-[var(--sl-ink)]"
            >
              <X className="h-3 w-3" />
            </button>
          )}
        </span>
      ))}
      {!disabled && (
        <input
          id={id}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={handleKeyDown}
          onBlur={() => commit()}
          placeholder={placeholder}
          className="min-w-36 flex-1 bg-transparent px-1 py-0.5 outline-none text-xs font-mono"
        />
      )}
    </div>
  );
}

export function SystemSettingsPage() {
  const { t } = useI18n();
  const [activeTab, setActiveTab] = useState<SettingsTab>('retrieval');
  const [searchQuery, setSearchQuery] = useState('');
  const [draftValues, setDraftValues] = useState<Record<string, unknown>>({});
  const [draftResets, setDraftResets] = useState<Set<string>>(() => new Set());
  const [draftSecrets, setDraftSecrets] = useState<Record<string, SecretDraftState>>({});
  const [reason, setReason] = useState('');
  const [saveFeedback, setSaveFeedback] = useState('');
  const [saveError, setSaveError] = useState('');

  const settingsQuery = useSystemSettingsQuery();
  const auditQuery = useSystemSettingsAuditQuery(25, 0, {
    enabled: activeTab === 'history',
  });
  const testEmbeddingMutation = useTestEmbeddingMutation();
  const updateMutation = useUpdateSystemSettingsMutation();

  const snapshot = settingsQuery.data;

  function clearLocalDrafts() {
    setDraftValues({});
    setDraftResets(new Set());
    setDraftSecrets({});
    setReason('');
    setSaveError('');
  }

  function effectiveDraftValue(item: SystemSettingsItem): unknown {
    if (draftResets.has(item.key)) {
      return item.env_default;
    }
    if (Object.prototype.hasOwnProperty.call(draftValues, item.key)) {
      return draftValues[item.key];
    }
    return item.value;
  }

  function setFieldValue(item: SystemSettingsItem, nextValue: unknown) {
    setSaveFeedback('');
    setSaveError('');
    setDraftResets((prev) => {
      if (!prev.has(item.key)) return prev;
      const copy = new Set(prev);
      copy.delete(item.key);
      return copy;
    });
    setDraftValues((prev) => {
      const copy = { ...prev };
      if (valuesEqual(nextValue, item.value)) {
        delete copy[item.key];
      } else {
        copy[item.key] = nextValue;
      }
      return copy;
    });
  }

  function queueResetToEnv(item: SystemSettingsItem) {
    setSaveFeedback('');
    setSaveError('');
    if (!item.modified) {
      // Only a local unsaved edit existed; revert locally.
      setDraftValues((prev) => {
        const copy = { ...prev };
        delete copy[item.key];
        return copy;
      });
      setDraftSecrets((prev) => {
        const copy = { ...prev };
        delete copy[item.key];
        return copy;
      });
      return;
    }
    setDraftValues((prev) => {
      const copy = { ...prev };
      delete copy[item.key];
      return copy;
    });
    setDraftSecrets((prev) => {
      const copy = { ...prev };
      delete copy[item.key];
      return copy;
    });
    setDraftResets((prev) => {
      const copy = new Set(prev);
      if (copy.has(item.key)) {
        copy.delete(item.key);
      } else {
        copy.add(item.key);
      }
      return copy;
    });
  }

  function updateSecretDraft(key: string, patch: Partial<SecretDraftState>) {
    setSaveFeedback('');
    setSaveError('');
    setDraftResets((prev) => {
      if (!prev.has(key)) return prev;
      const copy = new Set(prev);
      copy.delete(key);
      return copy;
    });
    setDraftSecrets((prev) => {
      const current = prev[key] ?? { value: '', clear: false, visible: false };
      return { ...prev, [key]: { ...current, ...patch } };
    });
  }

  const dirtyPayload = useMemo(() => {
    const updates: Record<string, unknown> = {};
    const resetKeys: string[] = [];
    const secretUpdates: Record<string, string | null> = {};

    if (!snapshot) {
      return { updates, resetKeys, secretUpdates, dirtyCount: 0 };
    }

    const byKey = new Map(snapshot.items.map((item) => [item.key, item]));
    for (const key of draftResets) {
      if (byKey.has(key)) resetKeys.push(key);
    }
    for (const [key, value] of Object.entries(draftValues)) {
      if (draftResets.has(key)) continue;
      const item = byKey.get(key);
      if (item && !valuesEqual(value, item.value)) {
        updates[key] = value;
      }
    }
    for (const [key, state] of Object.entries(draftSecrets)) {
      if (draftResets.has(key)) continue;
      if (state.clear) {
        secretUpdates[key] = null;
      } else if (state.value.trim()) {
        secretUpdates[key] = state.value.trim();
      }
    }

    const dirtyCount =
      Object.keys(updates).length +
      resetKeys.length +
      Object.keys(secretUpdates).length;
    return { updates, resetKeys, secretUpdates, dirtyCount };
  }, [draftResets, draftSecrets, draftValues, snapshot]);

  const filteredItems = useMemo(() => {
    if (!snapshot) return [];
    const q = searchQuery.trim().toLowerCase();
    if (q) {
      return snapshot.items.filter(
        (item) =>
          item.key.toLowerCase().includes(q) ||
          item.description.toLowerCase().includes(q),
      );
    }
    if (activeTab === 'history') return [];
    return snapshot.items.filter((item) => item.category === activeTab);
  }, [activeTab, searchQuery, snapshot]);

  function handleSave() {
    if (!snapshot || dirtyPayload.dirtyCount === 0) return;
    setSaveError('');
    setSaveFeedback('');
    const cleanedReason = reason.trim();
    if (cleanedReason.length < 10) {
      setSaveError(t('settings.reasonTooShort'));
      return;
    }

    for (const [key, value] of Object.entries(dirtyPayload.updates)) {
      if (typeof value === 'string') {
        const item = snapshot.items.find((entry) => entry.key === key);
        if (item && (item.value_type === 'int' || item.value_type === 'float')) {
          setSaveError(`${key}: ${t('settings.invalidNumber')}`);
          return;
        }
      }
    }

    updateMutation.mutate(
      {
        version: snapshot.version,
        updates: dirtyPayload.updates,
        reset_keys: dirtyPayload.resetKeys,
        secret_updates: dirtyPayload.secretUpdates,
        reason: cleanedReason,
      },
      {
        onSuccess: () => {
          clearLocalDrafts();
          setSaveFeedback(t('settings.saveSuccess'));
        },
        onError: (err) => {
          if (err instanceof ApiError && err.status === 409) {
            setSaveError(t('settings.conflictError'));
          } else {
            setSaveError(err.message);
          }
        },
      },
    );
  }

  function handleTestEmbedding() {
    if (!snapshot) return;
    const byKey = new Map(snapshot.items.map((item) => [item.key, item]));
    const urlItem = byKey.get('embed_base_url');
    const modelItem = byKey.get('embed_model');
    const dimItem = byKey.get('embed_dim');
    const timeoutItem = byKey.get('embed_timeout_ms');
    const apiDraft = draftSecrets.embed_api_key;
    const resetApiKey = draftResets.has('embed_api_key');

    testEmbeddingMutation.mutate({
      embed_base_url: urlItem ? String(effectiveDraftValue(urlItem) ?? '') : undefined,
      embed_model: modelItem ? String(effectiveDraftValue(modelItem) ?? '') : undefined,
      embed_dim: dimItem ? Number(effectiveDraftValue(dimItem)) : undefined,
      embed_timeout_ms: timeoutItem ? Number(effectiveDraftValue(timeoutItem)) : undefined,
      embed_api_key: !resetApiKey && apiDraft && !apiDraft.clear && apiDraft.value.trim()
        ? apiDraft.value.trim()
        : undefined,
      clear_api_key: Boolean(apiDraft?.clear),
    });
  }

  const showSearchResults = Boolean(searchQuery.trim());

  return (
    <div className="space-y-5 pb-24">
      {/* Header & Search */}
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="space-y-1">
          <h2 className="text-lg font-bold tracking-tight">{t('settings.title')}</h2>
          <p className="text-sm text-[var(--sl-ink-muted)] max-w-3xl">
            {t('settings.subtitle')}
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => {
              void settingsQuery.refetch();
              if (activeTab === 'history') void auditQuery.refetch();
            }}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] hover:border-[var(--sl-accent)] text-xs font-medium transition-colors"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${settingsQuery.isFetching ? 'animate-spin' : ''}`} />
            {t('common.refresh')}
          </button>
        </div>
      </div>

      {/* Status metadata strip */}
      {snapshot && (
        <div className="sl-card rounded-lg px-4 py-3 flex flex-wrap items-center justify-between gap-3 text-xs">
          <div className="flex flex-wrap items-center gap-4 font-mono">
            <div>
              <span className="text-[var(--sl-ink-subtle)]">{t('settings.versionLabel')}: </span>
              <span className="font-semibold text-[var(--sl-ink)]">v{snapshot.version}</span>
            </div>
            <div>
              <span className="text-[var(--sl-ink-subtle)]">{t('settings.updatedByLabel')}: </span>
              <span className="text-[var(--sl-ink)]">
                {snapshot.updated_by && snapshot.updated_at
                  ? `${snapshot.updated_by} · ${new Date(snapshot.updated_at).toLocaleString()}`
                  : t('settings.updatedNever')}
              </span>
            </div>
          </div>

          <div className="relative w-full sm:w-72">
            <Search className="w-3.5 h-3.5 text-[var(--sl-ink-subtle)] absolute left-2.5 top-1/2 -translate-y-1/2" />
            <input
              type="text"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder={t('settings.searchPlaceholder')}
              aria-label={t('settings.searchPlaceholder')}
              className="w-full pl-8 pr-7 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs outline-none focus:border-[var(--sl-accent)]"
            />
            {searchQuery && (
              <button
                type="button"
                aria-label={t('settings.clearSearch')}
                onClick={() => setSearchQuery('')}
                className="absolute right-2 top-1/2 -translate-y-1/2 text-[var(--sl-ink-subtle)] hover:text-[var(--sl-ink)]"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            )}
          </div>
        </div>
      )}

      {/* Pending Restart Banner */}
      {snapshot && snapshot.pending_restart_keys.length > 0 && (
        <div
          role="status"
          className="rounded-lg border border-[var(--sl-amber)]/40 bg-[var(--sl-amber)]/10 px-4 py-3 text-xs space-y-1.5"
        >
          <div className="flex items-center gap-2 font-semibold text-[var(--sl-amber)]">
            <AlertTriangle className="w-4 h-4 shrink-0" />
            <span>{t('settings.restartBannerTitle')}</span>
          </div>
          <p className="text-[var(--sl-ink-muted)]">{t('settings.restartBannerDesc')}</p>
          <div className="flex flex-wrap gap-1.5 pt-0.5">
            {snapshot.pending_restart_keys.map((key) => (
              <code
                key={key}
                className="px-1.5 py-0.5 rounded bg-[var(--sl-surface)] border border-[var(--sl-amber)]/30 font-mono text-[11px] text-[var(--sl-ink)]"
              >
                {key}
              </code>
            ))}
          </div>
        </div>
      )}

      {saveFeedback && (
        <div
          role="status"
          className="rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-4 py-2.5 text-xs text-emerald-700 dark:text-emerald-300 flex items-center gap-2"
        >
          <CheckCircle2 className="w-4 h-4 shrink-0" />
          <span>{saveFeedback}</span>
        </div>
      )}

      {saveError && (
        <div
          role="alert"
          className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-4 py-2.5 text-xs text-rose-700 dark:text-rose-300"
        >
          {saveError}
        </div>
      )}

      {/* Category Tabs */}
      <div className="flex flex-wrap gap-1.5 border-b border-[var(--sl-border)] pb-2">
        {CATEGORY_TABS.map((tab) => {
          const isActive = !showSearchResults && activeTab === tab.id;
          return (
            <button
              key={tab.id}
              type="button"
              onClick={() => {
                setSearchQuery('');
                setActiveTab(tab.id);
              }}
              className={`px-3 py-1.5 rounded-md text-xs font-medium border transition-colors ${
                isActive
                  ? 'bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] border-[var(--sl-accent)]/35'
                  : 'border-transparent text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)] hover:bg-[var(--sl-surface)]'
              }`}
            >
              {tab.id === 'history' && <History className="w-3.5 h-3.5 inline mr-1.5 -mt-0.5" />}
              {t(tab.labelKey)}
            </button>
          );
        })}
      </div>

      {/* Loading / Error states */}
      {settingsQuery.isLoading && (
        <div className="sl-card rounded-lg p-6 text-sm text-[var(--sl-ink-muted)] font-mono">
          {t('common.loading')}
        </div>
      )}

      {settingsQuery.isError && (
        <div className="sl-card rounded-lg p-6 text-sm text-rose-600 dark:text-rose-400">
          {t('settings.loadError')}: {settingsQuery.error.message}
        </div>
      )}

      {/* Retrieval Connectivity Probe Panel */}
      {!showSearchResults && activeTab === 'retrieval' && snapshot && (
        <div className="sl-card rounded-lg p-4 flex flex-wrap items-center justify-between gap-3">
          <div className="space-y-0.5">
            <div className="text-xs font-semibold flex items-center gap-1.5">
              <Sparkles className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
              <span>{t('settings.testEmbeddingTitle')}</span>
            </div>
            <p className="text-xs text-[var(--sl-ink-muted)]">{t('settings.testEmbeddingDesc')}</p>
            {testEmbeddingMutation.data && (
              <div className="pt-1 text-xs font-mono">
                {testEmbeddingMutation.data.ok ? (
                  <span className="text-emerald-600 dark:text-emerald-400">
                    {t('settings.testEmbeddingOk')} · {testEmbeddingMutation.data.latency_ms}ms · dim=
                    {testEmbeddingMutation.data.dimension}
                  </span>
                ) : (
                  <span className="text-rose-600 dark:text-rose-400">
                    {t('settings.testEmbeddingFailed')} ({testEmbeddingMutation.data.error_reason}):{' '}
                    {testEmbeddingMutation.data.error}
                  </span>
                )}
              </div>
            )}
            {testEmbeddingMutation.isError && (
              <div className="pt-1 text-xs text-rose-600 dark:text-rose-400 font-mono">
                {testEmbeddingMutation.error.message}
              </div>
            )}
          </div>
          <button
            type="button"
            disabled={testEmbeddingMutation.isPending}
            onClick={handleTestEmbedding}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border border-[var(--sl-accent)]/40 bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] hover:opacity-90 text-xs font-medium disabled:opacity-50"
          >
            <Sparkles className="w-3.5 h-3.5" />
            {testEmbeddingMutation.isPending
              ? t('settings.testEmbeddingRunning')
              : t('settings.testEmbeddingBtn')}
          </button>
        </div>
      )}

      {/* Boot Read-Only Notice */}
      {!showSearchResults && activeTab === 'boot' && snapshot && (
        <div className="rounded-lg border border-[var(--sl-border)] bg-[var(--sl-surface)] px-4 py-3 text-xs text-[var(--sl-ink-muted)] flex items-center gap-2">
          <Lock className="w-4 h-4 shrink-0 text-[var(--sl-ink-subtle)]" />
          <span>{t('settings.bootNotice')}</span>
        </div>
      )}

      {/* Settings List */}
      {(showSearchResults || activeTab !== 'history') && snapshot && (
        <div className="space-y-3">
          {filteredItems.length === 0 ? (
            <div className="sl-card rounded-lg p-6 text-sm text-[var(--sl-ink-muted)] text-center">
              {t('settings.noMatchingFields')}
            </div>
          ) : (
            filteredItems.map((item) => {
              const isResetQueued = draftResets.has(item.key);
              const secretDraft = draftSecrets[item.key];
              const currentValue = effectiveDraftValue(item);
              const hasLocalEdit =
                isResetQueued ||
                Object.prototype.hasOwnProperty.call(draftValues, item.key) ||
                Boolean(secretDraft && (secretDraft.clear || secretDraft.value.trim()));

              return (
                <div
                  key={item.key}
                  className={`sl-card rounded-lg p-4 transition-colors ${
                    hasLocalEdit ? 'border-[var(--sl-accent)]/50' : ''
                  }`}
                >
                  <div className="grid grid-cols-1 lg:grid-cols-12 gap-4 items-start">
                    {/* Metadata */}
                    <div className="lg:col-span-6 space-y-1.5">
                      <div className="flex flex-wrap items-center gap-2">
                        <code className="font-mono text-xs font-bold text-[var(--sl-ink)]">
                          {item.key}
                        </code>
                        <ApplyModeBadge
                          mode={item.apply_mode}
                          restartPending={item.restart_pending}
                          t={t}
                        />
                        {showSearchResults && (
                          <span className="rounded px-1.5 py-0.5 text-[10px] font-mono bg-[var(--sl-bg)] border border-[var(--sl-border)] text-[var(--sl-ink-subtle)]">
                            {t(CATEGORY_LABEL_MAP[item.category])}
                          </span>
                        )}
                        {item.modified && !isResetQueued && (
                          <span className="rounded px-1.5 py-0.5 text-[10px] font-mono bg-[var(--sl-accent-soft)] text-[var(--sl-accent)]">
                            {t('settings.badgeModified')}
                          </span>
                        )}
                        {isResetQueued && (
                          <span className="rounded px-1.5 py-0.5 text-[10px] font-mono bg-[var(--sl-amber)]/15 text-[var(--sl-amber)]">
                            {t('settings.resetQueued')}
                          </span>
                        )}
                      </div>
                      <p className="text-xs text-[var(--sl-ink-muted)] leading-relaxed">
                        {item.description}
                      </p>
                      <div className="flex flex-wrap items-center gap-3 text-[11px] font-mono text-[var(--sl-ink-subtle)]">
                        <span>
                          {t('settings.envDefaultLabel')}: {formatEnvDefault(item, t)}
                        </span>
                        {item.min_value !== null && (
                          <span>
                            {t('settings.constraintsMin')}: {item.min_value}
                          </span>
                        )}
                        {item.max_value !== null && (
                          <span>
                            {t('settings.constraintsMax')}: {item.max_value}
                          </span>
                        )}
                      </div>
                    </div>

                    {/* Control */}
                    <div className="lg:col-span-6 space-y-2">
                      {item.secret ? (
                        <div className="space-y-2">
                          <div className="flex items-center justify-between gap-2 text-xs">
                            <span className="font-mono">
                              {secretDraft?.clear
                                ? t('settings.badgeCleared')
                                : item.configured
                                  ? t('settings.badgeConfigured')
                                  : t('settings.badgeNotSet')}
                            </span>
                            {item.editable && (
                              <button
                                type="button"
                                onClick={() =>
                                  updateSecretDraft(item.key, {
                                    clear: !(secretDraft?.clear ?? false),
                                    value: '',
                                  })
                                }
                                className="text-xs font-medium text-[var(--sl-amber)] hover:underline"
                              >
                                {secretDraft?.clear
                                  ? t('settings.secretUndoClear')
                                  : t('settings.secretClearAction')}
                              </button>
                            )}
                          </div>
                          {item.editable && !secretDraft?.clear && (
                            <div className="relative">
                              <input
                                type={secretDraft?.visible ? 'text' : 'password'}
                                aria-label={item.key}
                                value={secretDraft?.value ?? ''}
                                onChange={(e) =>
                                  updateSecretDraft(item.key, { value: e.target.value })
                                }
                                placeholder={t('settings.secretReplacePlaceholder')}
                                className="w-full pr-9 pl-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono outline-none focus:border-[var(--sl-accent)]"
                              />
                              <button
                                type="button"
                                aria-label={
                                  secretDraft?.visible
                                    ? t('settings.secretHide')
                                    : t('settings.secretShow')
                                }
                                onClick={() =>
                                  updateSecretDraft(item.key, {
                                    visible: !(secretDraft?.visible ?? false),
                                  })
                                }
                                className="absolute right-2.5 top-1/2 -translate-y-1/2 text-[var(--sl-ink-subtle)] hover:text-[var(--sl-ink)]"
                              >
                                {secretDraft?.visible ? (
                                  <EyeOff className="w-3.5 h-3.5" />
                                ) : (
                                  <Eye className="w-3.5 h-3.5" />
                                )}
                              </button>
                            </div>
                          )}
                        </div>
                      ) : item.value_type === 'bool' ? (
                        <button
                          type="button"
                          role="switch"
                          aria-checked={Boolean(currentValue)}
                          aria-label={item.key}
                          disabled={!item.editable}
                          onClick={() => setFieldValue(item, !currentValue)}
                          className={`inline-flex items-center gap-2 px-3 py-1.5 rounded-md border text-xs font-medium transition-colors ${
                            Boolean(currentValue)
                              ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
                              : 'border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-[var(--sl-ink-muted)]'
                          } disabled:opacity-60`}
                        >
                          <span
                            className={`w-2 h-2 rounded-full ${
                              Boolean(currentValue) ? 'bg-emerald-500' : 'bg-[var(--sl-ink-subtle)]'
                            }`}
                          />
                          {Boolean(currentValue)
                            ? t('settings.enabledLabel')
                            : t('settings.disabledLabel')}
                        </button>
                      ) : item.value_type === 'enum' ? (
                        <select
                          aria-label={item.key}
                          disabled={!item.editable}
                          value={String(currentValue ?? '')}
                          onChange={(e) => setFieldValue(item, e.target.value)}
                          className="w-full px-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono outline-none focus:border-[var(--sl-accent)] disabled:opacity-60"
                        >
                          {item.options.map((opt) => (
                            <option key={opt} value={opt}>
                              {opt}
                            </option>
                          ))}
                        </select>
                      ) : item.value_type === 'string_list' ? (
                        <StringListEditor
                          id={`setting-${item.key}`}
                          value={Array.isArray(currentValue) ? (currentValue as string[]) : []}
                          disabled={!item.editable}
                          placeholder={t('settings.listPlaceholder')}
                          removeLabel={t('users.removeTag')}
                          onChange={(next) => setFieldValue(item, next)}
                        />
                      ) : item.value_type === 'int' || item.value_type === 'float' ? (
                        <input
                          type="number"
                          aria-label={item.key}
                          disabled={!item.editable}
                          step={item.value_type === 'float' ? 'any' : '1'}
                          min={item.min_value ?? undefined}
                          max={item.max_value ?? undefined}
                          value={
                            currentValue === null || currentValue === undefined
                              ? ''
                              : String(currentValue)
                          }
                          onChange={(e) => {
                            const raw = e.target.value;
                            if (raw.trim() === '') {
                              setFieldValue(item, '');
                              return;
                            }
                            const num =
                              item.value_type === 'int'
                                ? Number.parseInt(raw, 10)
                                : Number.parseFloat(raw);
                            setFieldValue(item, Number.isNaN(num) ? raw : num);
                          }}
                          className="w-full px-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono outline-none focus:border-[var(--sl-accent)] disabled:opacity-60"
                        />
                      ) : (
                        <input
                          type="text"
                          aria-label={item.key}
                          disabled={!item.editable}
                          value={currentValue === null || currentValue === undefined ? '' : String(currentValue)}
                          placeholder={
                            item.value_type === 'nullable_string'
                              ? t('settings.nullablePlaceholder')
                              : undefined
                          }
                          onChange={(e) => {
                            const val = e.target.value;
                            setFieldValue(
                              item,
                              item.value_type === 'nullable_string' && val.trim() === ''
                                ? null
                                : val,
                            );
                          }}
                          className="w-full px-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono outline-none focus:border-[var(--sl-accent)] disabled:opacity-60"
                        />
                      )}

                      {item.editable && (item.modified || hasLocalEdit) && (
                        <div className="flex justify-end">
                          <button
                            type="button"
                            onClick={() => queueResetToEnv(item)}
                            className="inline-flex items-center gap-1 text-[11px] font-medium text-[var(--sl-ink-muted)] hover:text-[var(--sl-accent)]"
                          >
                            <RotateCcw className="w-3 h-3" />
                            {item.modified ? t('settings.resetToEnv') : t('settings.undoDraft')}
                          </button>
                        </div>
                      )}
                    </div>
                  </div>
                </div>
              );
            })
          )}
        </div>
      )}

      {/* Change History Tab */}
      {!showSearchResults && activeTab === 'history' && (
        <div className="sl-card rounded-lg overflow-hidden">
          {auditQuery.isLoading ? (
            <div className="p-6 text-xs font-mono text-[var(--sl-ink-muted)]">
              {t('settings.historyLoading')}
            </div>
          ) : (auditQuery.data?.items.length ?? 0) === 0 ? (
            <div className="p-6 text-sm text-[var(--sl-ink-muted)] text-center">
              {t('settings.historyEmpty')}
            </div>
          ) : (
            <div className="divide-y divide-[var(--sl-border)]">
              {auditQuery.data?.items.map((event) => (
                <div key={event.event_id} className="p-4 space-y-2 text-xs">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-3 font-mono">
                      <span className="font-semibold text-[var(--sl-ink)]">
                        {new Date(event.created_at).toLocaleString()}
                      </span>
                      <span className="text-[var(--sl-ink-muted)]">
                        {t('settings.historyActor')}: {event.actor_user_id}
                      </span>
                    </div>
                    <span className="font-mono text-[11px] text-[var(--sl-ink-subtle)]">
                      {event.trace_id}
                    </span>
                  </div>
                  {event.reason && (
                    <div className="text-[var(--sl-ink)]">
                      <span className="text-[var(--sl-ink-subtle)] mr-1">
                        {t('settings.historyReason')}:
                      </span>
                      {event.reason}
                    </div>
                  )}
                  <div className="grid grid-cols-1 md:grid-cols-2 gap-2 pt-1 font-mono text-[11px]">
                    <div className="rounded border border-[var(--sl-border)] bg-[var(--sl-bg)] p-2 overflow-x-auto">
                      <div className="text-[var(--sl-ink-subtle)] mb-1">
                        {t('settings.historyBefore')}
                      </div>
                      <pre className="whitespace-pre-wrap break-all">
                        {JSON.stringify(event.before_state ?? {}, null, 2)}
                      </pre>
                    </div>
                    <div className="rounded border border-[var(--sl-border)] bg-[var(--sl-bg)] p-2 overflow-x-auto">
                      <div className="text-[var(--sl-ink-subtle)] mb-1">
                        {t('settings.historyAfter')}
                      </div>
                      <pre className="whitespace-pre-wrap break-all">
                        {JSON.stringify(event.after_state ?? {}, null, 2)}
                      </pre>
                    </div>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Sticky Save Bar */}
      {dirtyPayload.dirtyCount > 0 && (
        <div className="sticky bottom-4 z-20 sl-card rounded-lg border-[var(--sl-accent)]/40 shadow-lg p-4 space-y-3 bg-[var(--sl-surface)]">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="text-xs font-semibold text-[var(--sl-accent)] font-mono">
              {dirtyPayload.dirtyCount} {t('settings.dirtyCount')}
            </div>
            <button
              type="button"
              onClick={clearLocalDrafts}
              className="text-xs text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]"
            >
              {t('settings.discardDraft')}
            </button>
          </div>
          <div className="flex flex-col sm:flex-row gap-3 items-stretch sm:items-end">
            <div className="flex-1 space-y-1">
              <label
                htmlFor="settings-change-reason"
                className="block text-[11px] font-medium text-[var(--sl-ink-muted)]"
              >
                {t('settings.reasonLabel')}
              </label>
              <input
                id="settings-change-reason"
                type="text"
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                placeholder={t('settings.reasonPlaceholder')}
                className="w-full px-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs outline-none focus:border-[var(--sl-accent)]"
              />
            </div>
            <button
              type="button"
              disabled={updateMutation.isPending}
              onClick={handleSave}
              className="inline-flex items-center justify-center gap-1.5 px-4 py-2 rounded-md bg-[var(--sl-accent)] text-white text-xs font-semibold hover:opacity-90 disabled:opacity-50"
            >
              <Save className="w-3.5 h-3.5" />
              {updateMutation.isPending ? t('settings.saving') : t('settings.saveChanges')}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
export default SystemSettingsPage;
