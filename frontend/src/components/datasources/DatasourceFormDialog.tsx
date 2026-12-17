import { AlertCircle, Database, Lock, X } from 'lucide-react';
import { useEffect, useState, type FormEvent } from 'react';
import {
  useCreateDatasourceMutation,
  useUpdateDatasourceMutation,
  type DatasourceCreateInput,
  type DatasourceUpdateInput,
} from '../../lib/adminApi';
import { ApiError, type DatasourcePublic } from '../../lib/api';
import { useAuth } from '../../lib/auth';
import { useI18n } from '../../lib/i18n';

type SupportedDialect = 'postgresql' | 'mysql' | 'doris';

const DIALECT_OPTIONS: { value: SupportedDialect; label: string; defaultPort: number }[] = [
  { value: 'postgresql', label: 'PostgreSQL', defaultPort: 5432 },
  { value: 'mysql', label: 'MySQL', defaultPort: 3306 },
  { value: 'doris', label: 'Apache Doris', defaultPort: 9030 },
];

const DIALECT_DEFAULT_PORTS: Record<SupportedDialect, number> = {
  postgresql: 5432,
  mysql: 3306,
  doris: 9030,
};

const SSL_MODE_OPTIONS = ['require', 'prefer', 'disable', 'verify-ca', 'verify-full'] as const;

interface DatasourceFormDialogProps {
  open: boolean;
  editingDatasource: DatasourcePublic | null;
  onClose: () => void;
  onSaved?: (saved: DatasourcePublic) => void;
}

function isSupportedDialect(value: string): value is SupportedDialect {
  return value === 'postgresql' || value === 'mysql' || value === 'doris';
}

export function DatasourceFormDialog({
  open,
  editingDatasource,
  onClose,
  onSaved,
}: DatasourceFormDialogProps) {
  const { caller } = useAuth();
  const { t } = useI18n();
  const isEdit = editingDatasource !== null;
  const isPlatformAdmin = Boolean(caller?.is_platform_admin);

  const [name, setName] = useState('');
  const [dialect, setDialect] = useState<SupportedDialect>('postgresql');
  const [host, setHost] = useState('');
  const [port, setPort] = useState('5432');
  const [databaseName, setDatabaseName] = useState('');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [sslMode, setSslMode] = useState('require');
  const [maxLimitRows, setMaxLimitRows] = useState('500');
  const [queryTimeoutSec, setQueryTimeoutSec] = useState('30');
  const [tenantId, setTenantId] = useState('');
  const [validationError, setValidationError] = useState<string | null>(null);

  const createMutation = useCreateDatasourceMutation();
  const updateMutation = useUpdateDatasourceMutation();

  const { reset: resetCreate } = createMutation;
  const { reset: resetUpdate } = updateMutation;

  useEffect(() => {
    if (!open) return;

    resetCreate();
    resetUpdate();
    setValidationError(null);

    if (editingDatasource) {
      const nextDialect = isSupportedDialect(editingDatasource.dialect)
        ? editingDatasource.dialect
        : 'postgresql';
      setName(editingDatasource.name);
      setDialect(nextDialect);
      setHost(editingDatasource.host);
      setPort(String(editingDatasource.port));
      setDatabaseName(editingDatasource.database_name);
      setUsername(editingDatasource.username);
      setPassword('');
      setSslMode(editingDatasource.ssl_mode || 'require');
      setMaxLimitRows(String(editingDatasource.max_limit_rows));
      setQueryTimeoutSec(String(editingDatasource.query_timeout_sec));
      setTenantId(editingDatasource.tenant_id ?? '');
    } else {
      setName('');
      setDialect('postgresql');
      setHost('');
      setPort('5432');
      setDatabaseName('');
      setUsername('');
      setPassword('');
      setSslMode('require');
      setMaxLimitRows('500');
      setQueryTimeoutSec('30');
      setTenantId('');
    }
  }, [open, editingDatasource, resetCreate, resetUpdate]);

  useEffect(() => {
    if (!open) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === 'Escape') {
        onClose();
      }
    }
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [open, onClose]);

  if (!open) {
    return null;
  }

  function handleDialectChange(nextDialect: SupportedDialect) {
    const prevDefault = DIALECT_DEFAULT_PORTS[dialect];
    setDialect(nextDialect);
    if (!isEdit && (port.trim() === '' || port.trim() === String(prevDefault))) {
      setPort(String(DIALECT_DEFAULT_PORTS[nextDialect]));
    }
  }

  const activeError = validationError
    ? validationError
    : createMutation.error ?? updateMutation.error;

  const isPending = createMutation.isPending || updateMutation.isPending;

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    setValidationError(null);

    const trimmedName = name.trim();
    const trimmedHost = host.trim();
    const trimmedDb = databaseName.trim();
    const trimmedUser = username.trim();

    if (!trimmedName || !trimmedHost || !trimmedDb || !trimmedUser) {
      setValidationError(t('datasources.form.validationRequired'));
      return;
    }

    if (!isEdit && password.length === 0) {
      setValidationError(t('datasources.form.validationPasswordRequired'));
      return;
    }

    const parsedPort = Number(port);
    if (!Number.isInteger(parsedPort) || parsedPort < 1 || parsedPort > 65535) {
      setValidationError(t('datasources.form.validationPort'));
      return;
    }

    const parsedMaxRows = Number(maxLimitRows);
    if (!Number.isInteger(parsedMaxRows) || parsedMaxRows < 1 || parsedMaxRows > 5000) {
      setValidationError(t('datasources.form.validationMaxRows'));
      return;
    }

    const parsedTimeout = Number(queryTimeoutSec);
    if (!Number.isInteger(parsedTimeout) || parsedTimeout < 1 || parsedTimeout > 86400) {
      setValidationError(t('datasources.form.validationTimeout'));
      return;
    }

    try {
      let saved: DatasourcePublic;
      if (isEdit && editingDatasource) {
        const payload: DatasourceUpdateInput = {
          name: trimmedName,
          dialect,
          host: trimmedHost,
          port: parsedPort,
          database_name: trimmedDb,
          username: trimmedUser,
          ssl_mode: sslMode.trim() || 'require',
          max_limit_rows: parsedMaxRows,
          query_timeout_sec: parsedTimeout,
        };
        if (password.length > 0) {
          payload.password = password;
        }
        if (isPlatformAdmin) {
          payload.tenant_id = tenantId.trim() ? tenantId.trim() : null;
        }
        saved = await updateMutation.mutateAsync({
          datasourceId: editingDatasource.id,
          payload,
        });
      } else {
        const payload: DatasourceCreateInput = {
          name: trimmedName,
          dialect,
          host: trimmedHost,
          port: parsedPort,
          database_name: trimmedDb,
          username: trimmedUser,
          password,
          ssl_mode: sslMode.trim() || 'require',
          max_limit_rows: parsedMaxRows,
          query_timeout_sec: parsedTimeout,
        };
        if (isPlatformAdmin) {
          payload.tenant_id = tenantId.trim() ? tenantId.trim() : null;
        }
        saved = await createMutation.mutateAsync(payload);
      }

      onSaved?.(saved);
      onClose();
    } catch {
      // Error surfaced via mutation.error
    }
  }

  function renderErrorBanner(err: unknown) {
    if (!err) return null;
    let headline = String(err);
    let traceId: string | null = null;
    if (typeof err === 'string') {
      headline = err;
    } else if (err instanceof ApiError) {
      headline = `${err.errorCode}: ${err.message}`;
      traceId = err.traceId;
    } else if (err instanceof Error) {
      headline = err.message;
    }

    return (
      <div
        role="alert"
        className="flex items-start gap-2.5 p-3 rounded-md border border-[var(--sl-crimson)]/40 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] text-xs"
      >
        <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
        <div className="min-w-0 space-y-0.5">
          <div className="font-mono break-words">{headline}</div>
          {traceId && (
            <div className="font-mono text-[10px] opacity-80">
              {t('common.trace')}: {traceId}
            </div>
          )}
        </div>
      </div>
    );
  }

  const sslChoices = SSL_MODE_OPTIONS.includes(sslMode as (typeof SSL_MODE_OPTIONS)[number])
    ? SSL_MODE_OPTIONS
    : [...SSL_MODE_OPTIONS, sslMode];

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 backdrop-blur-[1px] p-4"
      onClick={(e) => {
        if (e.target === e.currentTarget) {
          onClose();
        }
      }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="datasource-dialog-title"
        className="w-full max-w-2xl rounded-lg border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] shadow-xl overflow-hidden max-h-[90vh] flex flex-col"
      >
        {/* Header */}
        <div className="px-5 py-4 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex items-start justify-between gap-3">
          <div className="space-y-1">
            <div className="flex items-center gap-2 text-xs font-mono uppercase tracking-wider text-[var(--sl-accent)]">
              <Database className="w-3.5 h-3.5" />
              <span>{isEdit ? 'UPDATE // DATASOURCE' : 'REGISTER // DATASOURCE'}</span>
            </div>
            <h2 id="datasource-dialog-title" className="text-base font-bold tracking-tight">
              {isEdit ? t('datasources.form.editTitle') : t('datasources.form.createTitle')}
            </h2>
            <p className="text-xs text-[var(--sl-ink-muted)] flex items-center gap-1.5">
              <Lock className="w-3 h-3 text-[var(--sl-emerald)] shrink-0" />
              <span>{t('datasources.form.subtitle')}</span>
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label={t('common.close')}
            className="p-1.5 rounded-md border border-transparent hover:border-[var(--sl-border)] text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)] transition-colors"
          >
            <X className="w-4 h-4" />
          </button>
        </div>

        {/* Form Body */}
        <form onSubmit={handleSubmit} className="p-5 space-y-4 overflow-y-auto">
          {renderErrorBanner(activeError)}

          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            {/* Name */}
            <div>
              <label
                htmlFor="ds-name"
                className="block text-xs font-semibold text-[var(--sl-ink-muted)] mb-1"
              >
                {t('datasources.form.name')} *
              </label>
              <input
                id="ds-name"
                type="text"
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder={t('datasources.form.namePlaceholder')}
                className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-sm font-mono text-[var(--sl-ink)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
              />
            </div>

            {/* Dialect */}
            <div>
              <label
                htmlFor="ds-dialect"
                className="block text-xs font-semibold text-[var(--sl-ink-muted)] mb-1"
              >
                {t('datasources.form.dialect')} *
              </label>
              <select
                id="ds-dialect"
                value={dialect}
                onChange={(e) => handleDialectChange(e.target.value as SupportedDialect)}
                className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-sm font-mono text-[var(--sl-ink)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
              >
                {DIALECT_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label} ({opt.value})
                  </option>
                ))}
              </select>
            </div>

            {/* Host */}
            <div>
              <label
                htmlFor="ds-host"
                className="block text-xs font-semibold text-[var(--sl-ink-muted)] mb-1"
              >
                {t('datasources.form.host')} *
              </label>
              <input
                id="ds-host"
                type="text"
                value={host}
                onChange={(e) => setHost(e.target.value)}
                placeholder={t('datasources.form.hostPlaceholder')}
                className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-sm font-mono text-[var(--sl-ink)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
              />
            </div>

            {/* Port */}
            <div>
              <label
                htmlFor="ds-port"
                className="block text-xs font-semibold text-[var(--sl-ink-muted)] mb-1"
              >
                {t('datasources.form.port')} *
              </label>
              <input
                id="ds-port"
                type="number"
                min={1}
                max={65535}
                value={port}
                onChange={(e) => setPort(e.target.value)}
                className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-sm font-mono tabular-nums text-[var(--sl-ink)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
              />
            </div>

            {/* Database Name */}
            <div>
              <label
                htmlFor="ds-database"
                className="block text-xs font-semibold text-[var(--sl-ink-muted)] mb-1"
              >
                {t('datasources.form.databaseName')} *
              </label>
              <input
                id="ds-database"
                type="text"
                value={databaseName}
                onChange={(e) => setDatabaseName(e.target.value)}
                placeholder={t('datasources.form.databasePlaceholder')}
                className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-sm font-mono text-[var(--sl-ink)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
              />
            </div>

            {/* Username */}
            <div>
              <label
                htmlFor="ds-username"
                className="block text-xs font-semibold text-[var(--sl-ink-muted)] mb-1"
              >
                {t('datasources.form.username')} *
              </label>
              <input
                id="ds-username"
                type="text"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                placeholder={t('datasources.form.usernamePlaceholder')}
                className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-sm font-mono text-[var(--sl-ink)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
              />
            </div>

            {/* Password */}
            <div className="sm:col-span-2">
              <label
                htmlFor="ds-password"
                className="block text-xs font-semibold text-[var(--sl-ink-muted)] mb-1"
              >
                {t('datasources.form.password')} {!isEdit && '*'}
              </label>
              <input
                id="ds-password"
                type="password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                autoComplete="new-password"
                placeholder={
                  isEdit
                    ? t('datasources.form.passwordEditPlaceholder')
                    : t('datasources.form.passwordCreatePlaceholder')
                }
                className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-sm font-mono text-[var(--sl-ink)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
              />
              {isEdit && (
                <p className="mt-1 text-[11px] text-[var(--sl-ink-subtle)]">
                  {t('datasources.form.passwordEditHint')}
                </p>
              )}
            </div>

            {/* SSL Mode */}
            <div>
              <label
                htmlFor="ds-ssl-mode"
                className="block text-xs font-semibold text-[var(--sl-ink-muted)] mb-1"
              >
                {t('datasources.form.sslMode')}
              </label>
              <select
                id="ds-ssl-mode"
                value={sslMode}
                onChange={(e) => setSslMode(e.target.value)}
                className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-sm font-mono text-[var(--sl-ink)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
              >
                {sslChoices.map((mode) => (
                  <option key={mode} value={mode}>
                    {mode}
                  </option>
                ))}
              </select>
            </div>

            {/* Max Limit Rows */}
            <div>
              <label
                htmlFor="ds-max-rows"
                className="block text-xs font-semibold text-[var(--sl-ink-muted)] mb-1"
              >
                {t('datasources.form.maxLimitRows')}
              </label>
              <input
                id="ds-max-rows"
                type="number"
                min={1}
                max={5000}
                value={maxLimitRows}
                onChange={(e) => setMaxLimitRows(e.target.value)}
                className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-sm font-mono tabular-nums text-[var(--sl-ink)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
              />
            </div>

            {/* Query Timeout */}
            <div>
              <label
                htmlFor="ds-timeout"
                className="block text-xs font-semibold text-[var(--sl-ink-muted)] mb-1"
              >
                {t('datasources.form.queryTimeoutSec')}
              </label>
              <input
                id="ds-timeout"
                type="number"
                min={1}
                max={86400}
                value={queryTimeoutSec}
                onChange={(e) => setQueryTimeoutSec(e.target.value)}
                className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-sm font-mono tabular-nums text-[var(--sl-ink)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
              />
            </div>

            {/* Platform Admin Optional Tenant ID */}
            {isPlatformAdmin && (
              <div>
                <label
                  htmlFor="ds-tenant-id"
                  className="block text-xs font-semibold text-[var(--sl-ink-muted)] mb-1"
                >
                  {t('datasources.form.tenantId')}
                </label>
                <input
                  id="ds-tenant-id"
                  type="text"
                  value={tenantId}
                  onChange={(e) => setTenantId(e.target.value)}
                  placeholder={t('datasources.form.tenantIdPlaceholder')}
                  className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-sm font-mono text-[var(--sl-ink)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
                />
              </div>
            )}
          </div>

          {/* Footer */}
          <div className="pt-3 border-t border-[var(--sl-border)] flex items-center justify-end gap-2.5">
            <button
              type="button"
              onClick={onClose}
              disabled={isPending}
              className="px-3.5 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-ink-muted)] text-xs font-medium text-[var(--sl-ink)] transition-colors disabled:opacity-60"
            >
              {t('common.cancel')}
            </button>
            <button
              type="submit"
              disabled={isPending}
              className="px-4 py-2 rounded-md bg-[var(--sl-accent)] hover:bg-[var(--sl-accent-hover)] text-white dark:text-[#0C1014] text-xs font-semibold transition-colors disabled:opacity-60"
            >
              {isPending
                ? t('datasources.form.submitting')
                : isEdit
                  ? t('common.save')
                  : t('common.create')}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
