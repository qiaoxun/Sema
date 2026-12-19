import {
  AlertTriangle,
  Ban,
  Check,
  Copy,
  KeyRound,
  Plus,
  RefreshCw,
  Search,
  ShieldAlert,
  X,
} from 'lucide-react';
import { useMemo, useState, type FormEvent } from 'react';
import { useQuery } from '@tanstack/react-query';
import {
  adminKeys,
  queryUserTenants,
  useCreateMcpTokenMutation,
  useMcpTokenOptionsQuery,
  useMcpTokensQuery,
  useRevokeMcpTokenMutation,
} from '../lib/adminApi';
import type {
  McpTokenCreateResponse,
  McpTokenExpiryPreset,
  McpTokenRecord,
  McpTokenStatus,
} from '../lib/api';
import { useAuth } from '../lib/auth';
import { useI18n } from '../lib/i18n';

const EXPIRY_PRESETS: McpTokenExpiryPreset[] = ['7d', '30d', '90d', '1y', 'never'];

function formatDate(value: string | null, fallback: string): string {
  if (!value) return fallback;
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString();
}

function statusBadgeClass(status: McpTokenStatus): string {
  if (status === 'active') {
    return 'border-[var(--sl-emerald)]/40 bg-[var(--sl-emerald)]/10 text-[var(--sl-emerald)]';
  }
  if (status === 'revoked') {
    return 'border-[var(--sl-crimson)]/40 bg-[var(--sl-crimson)]/10 text-[var(--sl-crimson)]';
  }
  return 'border-[var(--sl-amber)]/40 bg-[var(--sl-amber)]/10 text-[var(--sl-amber)]';
}

function CopyButton({ value, label, copiedLabel }: { value: string; label: string; copiedLabel: string }) {
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      // Clipboard may be unavailable in restricted contexts.
    }
  };

  return (
    <button
      type="button"
      onClick={handleCopy}
      className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] text-[11px] font-medium transition-colors"
    >
      {copied ? <Check className="w-3.5 h-3.5 text-[var(--sl-emerald)]" /> : <Copy className="w-3.5 h-3.5" />}
      <span>{copied ? copiedLabel : label}</span>
    </button>
  );
}

export function McpTokensPage() {
  const { caller } = useAuth();
  const { t } = useI18n();

  const [statusFilter, setStatusFilter] = useState<'all' | McpTokenStatus>('all');
  const [search, setSearch] = useState('');
  const [tenantFilter, setTenantFilter] = useState('');

  const [showCreate, setShowCreate] = useState(false);
  const [name, setName] = useState('');
  const [subject, setSubject] = useState('');
  const [tenantId, setTenantId] = useState('');
  const [selectedRoles, setSelectedRoles] = useState<string[]>(['analyst']);
  const [scopesText, setScopesText] = useState('');
  const [expiresIn, setExpiresIn] = useState<McpTokenExpiryPreset>('30d');
  const [formError, setFormError] = useState<string | null>(null);

  const [revealed, setRevealed] = useState<McpTokenCreateResponse | null>(null);
  const [snippetTab, setSnippetTab] = useState<'http' | 'stdio' | 'curl'>('http');
  const [revokeTarget, setRevokeTarget] = useState<McpTokenRecord | null>(null);

  const optionsQuery = useMcpTokenOptionsQuery();
  const canSelectTenant = optionsQuery.data?.can_select_tenant ?? Boolean(caller?.is_platform_admin);
  const allowedRoles = optionsQuery.data?.allowed_roles ?? ['viewer', 'analyst', 'auditor'];
  const hs256Enabled = optionsQuery.data?.hs256_enabled ?? true;
  const defaultTenantId = optionsQuery.data?.default_tenant_id ?? caller?.tenant_id ?? '';

  const tenantsQuery = useQuery({
    queryKey: adminKeys.tenants(),
    queryFn: queryUserTenants,
    enabled: canSelectTenant,
  });

  const tenantOptions = useMemo(() => {
    const items = new Set<string>();
    for (const id of tenantsQuery.data?.items ?? []) {
      const trimmed = id.trim();
      if (trimmed) items.add(trimmed);
    }
    if (defaultTenantId.trim()) items.add(defaultTenantId.trim());
    if (tenantId.trim()) items.add(tenantId.trim());
    return Array.from(items).sort();
  }, [tenantsQuery.data?.items, defaultTenantId, tenantId]);

  const tokensQuery = useMcpTokensQuery({
    status: statusFilter,
    search: search.trim() || undefined,
    tenant_id: canSelectTenant && tenantFilter.trim() ? tenantFilter.trim() : undefined,
    limit: 100,
    offset: 0,
  });

  const createMutation = useCreateMcpTokenMutation({
    onSuccess: (data) => {
      setShowCreate(false);
      setFormError(null);
      setName('');
      setSubject('');
      setScopesText('');
      setExpiresIn('30d');
      setSnippetTab('http');
      setRevealed(data);
    },
    onError: (err) => {
      setFormError(err.message);
    },
  });

  const revokeMutation = useRevokeMcpTokenMutation({
    onSuccess: () => {
      setRevokeTarget(null);
    },
  });

  const openCreateModal = () => {
    setFormError(null);
    setTenantId(optionsQuery.data?.default_tenant_id ?? caller?.tenant_id ?? '');
    const defaultRole = allowedRoles.includes('analyst')
      ? ['analyst']
      : allowedRoles.length > 0
        ? [allowedRoles[0]]
        : [];
    setSelectedRoles(defaultRole);
    setExpiresIn('30d');
    setShowCreate(true);
  };

  const toggleRole = (role: string) => {
    setSelectedRoles((prev) =>
      prev.includes(role) ? prev.filter((item) => item !== role) : [...prev, role],
    );
  };

  const handleCreateSubmit = (event: FormEvent) => {
    event.preventDefault();
    const cleanName = name.trim();
    const cleanSubject = subject.trim();
    if (!cleanName || !cleanSubject) {
      setFormError(t('tokens.validationRequired'));
      return;
    }
    setFormError(null);
    const orgScopes = scopesText
      .split(',')
      .map((item) => item.trim())
      .filter(Boolean);

    createMutation.mutate({
      name: cleanName,
      subject: cleanSubject,
      tenant_id: canSelectTenant ? tenantId.trim() || undefined : undefined,
      roles: selectedRoles,
      org_scopes: orgScopes,
      expires_in: expiresIn,
    });
  };

  const snippets = useMemo(() => {
    if (!revealed) {
      return { http: '', stdio: '', curl: '' };
    }
    const origin =
      typeof window !== 'undefined' && window.location?.origin
        ? window.location.origin
        : 'http://localhost:8000';
    const isHttp = origin.startsWith('http://');
    return {
      http: JSON.stringify(
        {
          mcpServers: {
            'semantic-layer': {
              url: `${origin}/mcp`,
              headers: {
                Authorization: `Bearer ${revealed.token}`,
              },
            },
          },
        },
        null,
        2,
      ),
      stdio: JSON.stringify(
        {
          mcpServers: {
            'semantic-layer': {
              command: 'semantic-layer-mcp',
              args: ['--mode', 'proxy'],
              env: {
                SL_SERVER_URL: origin,
                ...(isHttp ? { SL_STDIO_ALLOW_INSECURE_HTTP: 'true' } : {}),
                SL_STDIO_AUTH_JWT: revealed.token,
              },
            },
          },
        },
        null,
        2,
      ),
      curl: `curl -X POST ${origin}/api/v1/agent/tools/search_semantic_assets \\\n  -H "Authorization: Bearer ${revealed.token}" \\\n  -H "Content-Type: application/json" \\\n  -d '{"query": "revenue", "top_k": 5}'`,
    };
  }, [revealed]);

  const items = tokensQuery.data?.items ?? [];

  const expiryLabel = (preset: McpTokenExpiryPreset) => {
    switch (preset) {
      case '7d':
        return t('tokens.expiry7d');
      case '30d':
        return t('tokens.expiry30d');
      case '90d':
        return t('tokens.expiry90d');
      case '1y':
        return t('tokens.expiry1y');
      case 'never':
        return t('tokens.expiryNever');
    }
  };

  const statusLabel = (status: McpTokenStatus) => {
    if (status === 'active') return t('tokens.statusActive');
    if (status === 'revoked') return t('tokens.statusRevoked');
    return t('tokens.statusExpired');
  };

  return (
    <div className="space-y-6 max-w-7xl mx-auto">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
        <div className="space-y-1">
          <div className="flex items-center gap-2.5">
            <KeyRound className="w-5 h-5 text-[var(--sl-accent)]" />
            <h1 className="text-xl font-bold tracking-tight">{t('tokens.title')}</h1>
          </div>
          <p className="text-sm text-[var(--sl-ink-muted)] max-w-3xl">{t('tokens.subtitle')}</p>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          <button
            type="button"
            onClick={() => {
              void tokensQuery.refetch();
              void optionsQuery.refetch();
            }}
            className="inline-flex items-center gap-1.5 px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] hover:border-[var(--sl-accent)] text-xs font-medium transition-colors"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${tokensQuery.isFetching ? 'animate-spin' : ''}`} />
            <span>{t('common.refresh')}</span>
          </button>
          <button
            type="button"
            onClick={openCreateModal}
            disabled={!hs256Enabled}
            className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-md bg-[var(--sl-accent)] text-[var(--sl-accent-ink)] hover:opacity-90 disabled:opacity-50 text-xs font-semibold transition-opacity"
          >
            <Plus className="w-4 h-4" />
            <span>{t('tokens.generate')}</span>
          </button>
        </div>
      </div>

      {!hs256Enabled && (
        <div className="rounded-lg border border-[var(--sl-amber)]/40 bg-[var(--sl-amber)]/10 px-4 py-3 flex items-start gap-3 text-sm text-[var(--sl-amber)]">
          <ShieldAlert className="w-4 h-4 shrink-0 mt-0.5" />
          <span>{t('tokens.hs256Unavailable')}</span>
        </div>
      )}

      {/* Filters */}
      <div className="sl-card rounded-lg p-4 flex flex-col sm:flex-row gap-3 items-stretch sm:items-center justify-between">
        <div className="flex flex-col sm:flex-row gap-3 flex-1">
          <div className="relative flex-1 max-w-md">
            <Search className="w-4 h-4 text-[var(--sl-ink-subtle)] absolute left-3 top-1/2 -translate-y-1/2" />
            <input
              type="text"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder={t('tokens.searchPlaceholder')}
              className="w-full pl-9 pr-3 py-1.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] text-sm focus:outline-none focus:border-[var(--sl-accent)]"
            />
          </div>
          <select
            aria-label={t('tokens.colStatus')}
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value as 'all' | McpTokenStatus)}
            className="px-3 py-1.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] text-sm focus:outline-none focus:border-[var(--sl-accent)]"
          >
            <option value="all">{t('tokens.filterStatusAll')}</option>
            <option value="active">{t('tokens.filterStatusActive')}</option>
            <option value="revoked">{t('tokens.filterStatusRevoked')}</option>
            <option value="expired">{t('tokens.filterStatusExpired')}</option>
          </select>
          {canSelectTenant && (
            <select
              aria-label={t('tokens.colTenant')}
              value={tenantFilter}
              onChange={(e) => setTenantFilter(e.target.value)}
              className="px-3 py-1.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] text-sm font-mono focus:outline-none focus:border-[var(--sl-accent)]"
            >
              <option value="">{t('users.allTenants')}</option>
              {tenantOptions.map((id) => (
                <option key={id} value={id}>
                  {id}
                </option>
              ))}
            </select>
          )}
        </div>
        <div className="text-xs font-mono text-[var(--sl-ink-subtle)]">
          {t('tokens.totalCount').replace('{count}', String(tokensQuery.data?.total ?? 0))}
        </div>
      </div>

      {/* Table */}
      <div className="sl-card rounded-lg overflow-hidden">
        {tokensQuery.isLoading ? (
          <div className="p-8 text-center text-sm text-[var(--sl-ink-muted)] font-mono">
            {t('tokens.loading')}
          </div>
        ) : tokensQuery.error ? (
          <div className="p-6 text-sm text-[var(--sl-crimson)]">{tokensQuery.error.message}</div>
        ) : items.length === 0 ? (
          <div className="p-10 text-center text-sm text-[var(--sl-ink-muted)]">{t('tokens.empty')}</div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-[var(--sl-border)] bg-[var(--sl-bg)]/60 text-[var(--sl-ink-subtle)] font-mono uppercase tracking-wider">
                <tr>
                  <th className="px-4 py-3">{t('tokens.colName')}</th>
                  <th className="px-4 py-3">{t('tokens.colSubject')}</th>
                  <th className="px-4 py-3">{t('tokens.colTenant')}</th>
                  <th className="px-4 py-3">{t('tokens.colRoles')}</th>
                  <th className="px-4 py-3">{t('tokens.colStatus')}</th>
                  <th className="px-4 py-3">{t('tokens.colExpires')}</th>
                  <th className="px-4 py-3">{t('tokens.colLastUsed')}</th>
                  <th className="px-4 py-3">{t('tokens.colCreatedBy')}</th>
                  <th className="px-4 py-3 text-right">{t('tokens.colActions')}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--sl-border)]">
                {items.map((item) => (
                  <tr key={item.id} className="hover:bg-[var(--sl-bg)]/40 transition-colors">
                    <td className="px-4 py-3">
                      <div className="font-semibold text-[var(--sl-ink)]">{item.name}</div>
                      <div className="font-mono text-[11px] text-[var(--sl-ink-subtle)]">
                        {item.token_prefix}
                      </div>
                    </td>
                    <td className="px-4 py-3 font-mono text-[var(--sl-ink-muted)]">{item.subject}</td>
                    <td className="px-4 py-3 font-mono">{item.tenant_id}</td>
                    <td className="px-4 py-3">
                      <div className="flex flex-wrap gap-1">
                        {item.roles.length > 0 ? (
                          item.roles.map((role) => (
                            <span
                              key={role}
                              className="px-1.5 py-0.5 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] font-mono text-[10px]"
                            >
                              {role}
                            </span>
                          ))
                        ) : (
                          <span className="text-[var(--sl-ink-subtle)]">{t('common.none')}</span>
                        )}
                      </div>
                      {item.org_scopes.length > 0 && (
                        <div className="mt-1 font-mono text-[10px] text-[var(--sl-ink-subtle)]">
                          scopes: {item.org_scopes.join(', ')}
                        </div>
                      )}
                    </td>
                    <td className="px-4 py-3">
                      <span
                        className={`inline-flex items-center px-2 py-0.5 rounded border text-[10px] font-mono font-semibold uppercase ${statusBadgeClass(item.status)}`}
                      >
                        {statusLabel(item.status)}
                      </span>
                    </td>
                    <td className="px-4 py-3 font-mono text-[11px] text-[var(--sl-ink-muted)] whitespace-nowrap">
                      {formatDate(item.expires_at, t('tokens.neverExpires'))}
                    </td>
                    <td className="px-4 py-3 font-mono text-[11px] text-[var(--sl-ink-muted)] whitespace-nowrap">
                      {formatDate(item.last_used_at, t('tokens.neverUsed'))}
                    </td>
                    <td className="px-4 py-3 font-mono text-[11px] text-[var(--sl-ink-muted)]">
                      {item.created_by}
                    </td>
                    <td className="px-4 py-3 text-right whitespace-nowrap">
                      {item.status !== 'revoked' ? (
                        <button
                          type="button"
                          onClick={() => setRevokeTarget(item)}
                          className="inline-flex items-center gap-1 px-2.5 py-1 rounded border border-[var(--sl-crimson)]/40 text-[var(--sl-crimson)] hover:bg-[var(--sl-crimson)]/10 text-[11px] font-medium transition-colors"
                        >
                          <Ban className="w-3 h-3" />
                          <span>{t('tokens.revoke')}</span>
                        </button>
                      ) : (
                        <span className="text-[11px] text-[var(--sl-ink-subtle)]">
                          {t('common.none')}
                        </span>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Create Token Modal */}
      {showCreate && (
        <div className="fixed inset-0 z-50 bg-black/60 flex items-center justify-center p-4">
          <div className="sl-card rounded-lg w-full max-w-lg max-h-[90vh] overflow-y-auto p-6 space-y-4">
            <div className="flex items-start justify-between gap-3">
              <div>
                <h2 className="text-base font-bold">{t('tokens.createTitle')}</h2>
                <p className="text-xs text-[var(--sl-ink-muted)] mt-1">{t('tokens.createDesc')}</p>
              </div>
              <button
                type="button"
                aria-label={t('common.close')}
                onClick={() => setShowCreate(false)}
                className="p-1 text-[var(--sl-ink-subtle)] hover:text-[var(--sl-ink)]"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <form onSubmit={handleCreateSubmit} className="space-y-4">
              <div className="space-y-1">
                <label htmlFor="mcp-token-name" className="block text-xs font-medium">
                  {t('tokens.fieldName')}
                </label>
                <input
                  id="mcp-token-name"
                  type="text"
                  value={name}
                  onChange={(e) => setName(e.target.value)}
                  placeholder={t('tokens.fieldNamePlaceholder')}
                  className="w-full px-3 py-2 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] text-sm focus:outline-none focus:border-[var(--sl-accent)]"
                  required
                />
              </div>

              <div className="space-y-1">
                <label htmlFor="mcp-token-subject" className="block text-xs font-medium">
                  {t('tokens.fieldSubject')}
                </label>
                <input
                  id="mcp-token-subject"
                  type="text"
                  value={subject}
                  onChange={(e) => setSubject(e.target.value)}
                  placeholder={t('tokens.fieldSubjectPlaceholder')}
                  className="w-full px-3 py-2 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] text-sm font-mono focus:outline-none focus:border-[var(--sl-accent)]"
                  required
                />
              </div>

              <div className="space-y-1">
                <label htmlFor="mcp-token-tenant" className="block text-xs font-medium">
                  {t('tokens.fieldTenant')}
                </label>
                <select
                  id="mcp-token-tenant"
                  value={tenantId}
                  onChange={(e) => setTenantId(e.target.value)}
                  disabled={!canSelectTenant}
                  className="w-full px-3 py-2 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] disabled:opacity-60 text-sm font-mono focus:outline-none focus:border-[var(--sl-accent)]"
                >
                  {tenantOptions.map((id) => (
                    <option key={id} value={id}>
                      {id}
                    </option>
                  ))}
                </select>
              </div>

              <div className="space-y-1.5">
                <div className="flex items-center justify-between">
                  <span className="text-xs font-medium">{t('tokens.fieldRoles')}</span>
                  {!canSelectTenant && (
                    <span className="text-[11px] text-[var(--sl-ink-subtle)]">
                      {t('tokens.fieldRolesHint')}
                    </span>
                  )}
                </div>
                <div className="flex flex-wrap gap-2">
                  {allowedRoles.map((role) => {
                    const active = selectedRoles.includes(role);
                    return (
                      <button
                        key={role}
                        type="button"
                        onClick={() => toggleRole(role)}
                        className={`px-2.5 py-1 rounded border font-mono text-xs transition-colors ${
                          active
                            ? 'border-[var(--sl-accent)] bg-[var(--sl-accent-soft)] text-[var(--sl-accent)]'
                            : 'border-[var(--sl-border)] bg-[var(--sl-bg)] text-[var(--sl-ink-muted)] hover:border-[var(--sl-border-strong)]'
                        }`}
                      >
                        {role}
                      </button>
                    );
                  })}
                </div>
              </div>

              <div className="space-y-1">
                <label htmlFor="mcp-token-scopes" className="block text-xs font-medium">
                  {t('tokens.fieldScopes')}
                </label>
                <input
                  id="mcp-token-scopes"
                  type="text"
                  value={scopesText}
                  onChange={(e) => setScopesText(e.target.value)}
                  placeholder={t('tokens.fieldScopesPlaceholder')}
                  className="w-full px-3 py-2 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] text-sm font-mono focus:outline-none focus:border-[var(--sl-accent)]"
                />
              </div>

              <div className="space-y-1">
                <label htmlFor="mcp-token-expiry" className="block text-xs font-medium">
                  {t('tokens.fieldExpiry')}
                </label>
                <select
                  id="mcp-token-expiry"
                  value={expiresIn}
                  onChange={(e) => setExpiresIn(e.target.value as McpTokenExpiryPreset)}
                  className="w-full px-3 py-2 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] text-sm focus:outline-none focus:border-[var(--sl-accent)]"
                >
                  {EXPIRY_PRESETS.map((preset) => (
                    <option key={preset} value={preset}>
                      {expiryLabel(preset)}
                    </option>
                  ))}
                </select>
                {expiresIn === 'never' && (
                  <div className="mt-2 rounded-md border border-[var(--sl-amber)]/40 bg-[var(--sl-amber)]/10 px-3 py-2 flex items-start gap-2 text-xs text-[var(--sl-amber)]">
                    <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                    <span>{t('tokens.neverExpiryWarning')}</span>
                  </div>
                )}
              </div>

              {formError && (
                <div className="rounded-md border border-[var(--sl-crimson)]/40 bg-[var(--sl-crimson)]/10 px-3 py-2 text-xs text-[var(--sl-crimson)]">
                  {formError}
                </div>
              )}

              <div className="flex justify-end gap-2 pt-2">
                <button
                  type="button"
                  onClick={() => setShowCreate(false)}
                  className="px-3.5 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-medium"
                >
                  {t('common.cancel')}
                </button>
                <button
                  type="submit"
                  disabled={createMutation.isPending}
                  className="px-4 py-2 rounded-md bg-[var(--sl-accent)] text-[var(--sl-accent-ink)] disabled:opacity-60 text-xs font-semibold"
                >
                  {createMutation.isPending ? t('tokens.creating') : t('tokens.createSubmit')}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* One-time Token Reveal Modal */}
      {revealed && (
        <div className="fixed inset-0 z-50 bg-black/70 flex items-center justify-center p-4">
          <div className="sl-card rounded-lg w-full max-w-2xl max-h-[90vh] overflow-y-auto p-6 space-y-4">
            <div className="space-y-1">
              <h2 className="text-base font-bold text-[var(--sl-emerald)]">
                {t('tokens.revealTitle')}
              </h2>
              <div className="rounded-md border border-[var(--sl-amber)]/40 bg-[var(--sl-amber)]/10 px-3 py-2 flex items-start gap-2 text-xs text-[var(--sl-amber)]">
                <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                <span>{t('tokens.revealWarning')}</span>
              </div>
            </div>

            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <span className="text-xs font-medium">{t('tokens.revealRawLabel')}</span>
                <CopyButton
                  value={revealed.token}
                  label={t('common.copy')}
                  copiedLabel={t('common.copied')}
                />
              </div>
              <pre className="p-3 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] font-mono text-xs break-all whitespace-pre-wrap select-all">
                {revealed.token}
              </pre>
            </div>

            <div className="space-y-2">
              <div className="flex items-center justify-between gap-2 flex-wrap">
                <div className="flex gap-1 border border-[var(--sl-border)] rounded-md p-0.5 bg-[var(--sl-bg)]">
                  {(['http', 'stdio', 'curl'] as const).map((tab) => (
                    <button
                      key={tab}
                      type="button"
                      onClick={() => setSnippetTab(tab)}
                      className={`px-2.5 py-1 rounded text-[11px] font-medium transition-colors ${
                        snippetTab === tab
                          ? 'bg-[var(--sl-accent-soft)] text-[var(--sl-accent)]'
                          : 'text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]'
                      }`}
                    >
                      {tab === 'http'
                        ? t('tokens.tabHttp')
                        : tab === 'stdio'
                          ? t('tokens.tabStdio')
                          : t('tokens.tabCurl')}
                    </button>
                  ))}
                </div>
                <CopyButton
                  value={snippets[snippetTab]}
                  label={t('common.copy')}
                  copiedLabel={t('common.copied')}
                />
              </div>
              <pre className="p-3 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] font-mono text-[11px] overflow-x-auto whitespace-pre">
                {snippets[snippetTab]}
              </pre>
            </div>

            <div className="flex justify-end pt-2">
              <button
                type="button"
                onClick={() => setRevealed(null)}
                className="px-4 py-2 rounded-md bg-[var(--sl-accent)] text-[var(--sl-accent-ink)] text-xs font-semibold"
              >
                {t('tokens.done')}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Revoke Confirmation Modal */}
      {revokeTarget && (
        <div className="fixed inset-0 z-50 bg-black/60 flex items-center justify-center p-4">
          <div className="sl-card rounded-lg w-full max-w-md p-6 space-y-4">
            <h2 className="text-base font-bold text-[var(--sl-crimson)]">
              {t('tokens.revokeTitle')}
            </h2>
            <p className="text-sm text-[var(--sl-ink-muted)]">{t('tokens.revokeDesc')}</p>
            <div className="rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] px-3 py-2 text-xs font-mono space-y-0.5">
              <div className="font-semibold text-[var(--sl-ink)]">{revokeTarget.name}</div>
              <div className="text-[var(--sl-ink-subtle)]">
                {revokeTarget.subject} · {revokeTarget.tenant_id} · {revokeTarget.token_prefix}
              </div>
            </div>
            {revokeMutation.error && (
              <div className="rounded-md border border-[var(--sl-crimson)]/40 bg-[var(--sl-crimson)]/10 px-3 py-2 text-xs text-[var(--sl-crimson)]">
                {revokeMutation.error.message}
              </div>
            )}
            <div className="flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setRevokeTarget(null)}
                className="px-3.5 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-medium"
              >
                {t('common.cancel')}
              </button>
              <button
                type="button"
                disabled={revokeMutation.isPending}
                onClick={() => revokeMutation.mutate(revokeTarget.id)}
                className="px-4 py-2 rounded-md bg-[var(--sl-crimson)] text-white disabled:opacity-60 text-xs font-semibold"
              >
                {revokeMutation.isPending ? t('tokens.revoking') : t('tokens.revokeConfirm')}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
