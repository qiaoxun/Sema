import { useMemo, useState, type FormEvent } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Download, KeyRound, RefreshCw, ShieldCheck, UserPlus, Users, X } from 'lucide-react';
import { TagListField } from '../components/users/TagListField';
import {
  adminKeys,
  createManagedUser,
  exportUserAdminAudit,
  exportUserAdminAuditCsv,
  queryManagedUsers,
  queryUserAdminAudit,
  queryUserTenants,
  resetManagedUserPassword,
  revokeManagedUserSessions,
  updateManagedUser,
} from '../lib/adminApi';
import type { ManagedUser, ManagedUsersQuery } from '../lib/api';
import { useAuth } from '../lib/auth';
import { useI18n } from '../lib/i18n';

const PAGE_SIZE = 25;
const SUGGESTED_ROLES = new Set(['viewer', 'analyst', 'auditor', 'admin', 'semantic_admin', 'platform_admin']);
const splitItems = (raw: string) => raw.split(',').map((item) => item.trim()).filter(Boolean);

export function UsersPage() {
  const { caller } = useAuth();
  const { t } = useI18n();
  const queryClient = useQueryClient();
  const platform = Boolean(caller?.is_platform_admin);
  const [search, setSearch] = useState('');
  const [role, setRole] = useState('');
  const [active, setActive] = useState('');
  const [tenant, setTenant] = useState('');
  const [sort, setSort] = useState<'username' | 'created_at' | 'updated_at'>('username');
  const [direction, setDirection] = useState<'asc' | 'desc'>('asc');
  const [offset, setOffset] = useState(0);
  const [editing, setEditing] = useState<ManagedUser | null>(null);
  const [creating, setCreating] = useState(false);
  const [auditUser, setAuditUser] = useState<ManagedUser | null>(null);
  const [formError, setFormError] = useState('');
  const [actionError, setActionError] = useState('');

  const params = useMemo<ManagedUsersQuery>(() => ({
    q: search.trim() || undefined,
    role: role || undefined,
    is_active: active === '' ? undefined : active === 'true',
    tenant_id: platform ? tenant || undefined : undefined,
    sort,
    direction,
    limit: PAGE_SIZE,
    offset,
  }), [search, role, active, platform, tenant, sort, direction, offset]);
  const usersQuery = useQuery({ queryKey: adminKeys.users(params), queryFn: () => queryManagedUsers(params) });
  const tenantsQuery = useQuery({ queryKey: adminKeys.tenants(), queryFn: queryUserTenants, enabled: platform });
  const auditQuery = useQuery({
    queryKey: adminKeys.userAudit(auditUser?.id ?? '', 25, 0),
    queryFn: () => queryUserAdminAudit(auditUser!.id),
    enabled: auditUser !== null,
  });
  const invalidateUsers = () => queryClient.invalidateQueries({ queryKey: ['admin', 'users'] });
  const createMutation = useMutation({ mutationFn: createManagedUser, onSuccess: async () => { await invalidateUsers(); setCreating(false); } });
  const updateMutation = useMutation({
    mutationFn: ({ id, data }: { id: string; data: Parameters<typeof updateManagedUser>[1] }) => updateManagedUser(id, data),
    onSuccess: async () => { await invalidateUsers(); setEditing(null); },
  });
  const resetMutation = useMutation({
    mutationFn: ({ user, password, reason }: { user: ManagedUser; password: string; reason: string }) =>
      resetManagedUserPassword(user.id, { version: user.version, password, reason }),
    onSuccess: invalidateUsers,
    onError: (error) => setActionError(error.message),
  });
  const revokeMutation = useMutation({
    mutationFn: ({ user, reason }: { user: ManagedUser; reason: string }) =>
      revokeManagedUserSessions(user.id, { version: user.version, reason }),
    onSuccess: invalidateUsers,
    onError: (error) => setActionError(error.message),
  });

  const items = usersQuery.data?.items ?? [];
  const total = usersQuery.data?.total ?? 0;

  function handleCreate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setFormError('');
    const data = new FormData(event.currentTarget);
    const tenantId = String(data.get('tenant_id') ?? '').trim();
    const reason = String(data.get('reason') ?? '').trim();
    const roles = splitItems(String(data.get('roles') ?? 'analyst'));
    const unknownRoles = roles.filter((role) => !SUGGESTED_ROLES.has(role));
    if (platform && unknownRoles.length && !window.confirm(`${t('users.unknownRoleConfirm')} ${unknownRoles.join(', ')}`)) return;
    const newTenant = platform && Boolean(tenantId) && !(tenantsQuery.data?.items ?? []).includes(tenantId);
    if (newTenant && !window.confirm(t('users.confirmNewTenant'))) return;
    createMutation.mutate({
      username: String(data.get('username') ?? ''),
      password: String(data.get('password') ?? ''),
      roles,
      org_scopes: splitItems(String(data.get('org_scopes') ?? '')),
      ...(reason ? { reason } : {}),
      ...(platform ? { tenant_id: tenantId, confirm_new_tenant: newTenant } : {}),
    }, { onError: (error) => setFormError(error.message) });
  }

  function handleUpdate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!editing) return;
    setFormError('');
    const data = new FormData(event.currentTarget);
    const roles = splitItems(String(data.get('roles') ?? ''));
    const unknownRoles = roles.filter((role) => !SUGGESTED_ROLES.has(role) && !editing.roles.includes(role));
    if (platform && unknownRoles.length && !window.confirm(`${t('users.unknownRoleConfirm')} ${unknownRoles.join(', ')}`)) return;
    const orgScopes = splitItems(String(data.get('org_scopes') ?? ''));
    const isActive = data.get('is_active') === 'on';
    const reason = String(data.get('reason') ?? '').trim();
    const tenantId = String(data.get('tenant_id') ?? '').trim();
    const tenantChanged = tenantId.toLowerCase() !== editing.tenant_id.toLowerCase();
    if ((editing.is_active && !isActive || (platform && tenantChanged)) && reason.length < 10) {
      setFormError(t('users.reasonRequired'));
      return;
    }
    const newTenant = platform && tenantChanged
      && !(tenantsQuery.data?.items ?? []).includes(tenantId);
    if (newTenant && !window.confirm(t('users.confirmNewTenant'))) return;
    updateMutation.mutate({
      id: editing.id,
      data: {
        version: editing.version,
        roles,
        org_scopes: orgScopes,
        is_active: isActive,
        ...(platform && tenantChanged ? { tenant_id: tenantId, confirm_new_tenant: newTenant } : {}),
        ...(reason ? { reason } : {}),
      },
    }, { onError: (error) => setFormError(error.message) });
  }

  function resetPassword(user: ManagedUser) {
    setActionError('');
    if (!window.confirm(`${t('users.resetConfirm')} ${user.username}?`)) return;
    const reason = window.prompt(t('users.reasonPrompt'));
    if (!reason) return;
    const password = window.prompt(t('users.temporaryPasswordPrompt'));
    if (!password) return;
    if (reason.trim().length < 10 || password.length < 12) {
      setActionError(t('users.reasonOrPasswordTooShort'));
      return;
    }
    resetMutation.mutate({ user, password, reason });
  }

  function revokeSessions(user: ManagedUser) {
    setActionError('');
    if (!window.confirm(t('users.revokeConfirm').replace('{username}', user.username))) return;
    const reason = window.prompt(t('users.reasonPrompt'));
    if (reason && reason.trim().length >= 10) revokeMutation.mutate({ user, reason });
    else if (reason) setActionError(t('users.reasonTooShort'));
  }

  async function exportAudit(format: 'json' | 'csv') {
    setFormError('');
    try {
      const content = format === 'json'
        ? JSON.stringify(await exportUserAdminAudit(tenant || undefined), null, 2)
        : await exportUserAdminAuditCsv(tenant || undefined);
      const blob = new Blob([content], { type: format === 'json' ? 'application/json' : 'text/csv' });
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = `admin-audit.${format}`;
      link.click();
      URL.revokeObjectURL(url);
    } catch (error) {
      setActionError(error instanceof Error ? error.message : t('users.exportFailed'));
    }
  }

  return (
    <div className="space-y-5" data-testid="users-page">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <div>
          <h2 className="text-xl font-bold tracking-tight">{t('users.title')}</h2>
          <p className="mt-1 text-sm text-[var(--sl-ink-muted)]">{t('users.subtitle')}</p>
        </div>
        <div className="flex gap-2">
          <button type="button" onClick={() => void usersQuery.refetch()} className="inline-flex items-center gap-2 rounded-md border border-[var(--sl-border-strong)] px-3 py-2 text-xs">
            <RefreshCw className={`h-3.5 w-3.5 ${usersQuery.isFetching ? 'animate-spin' : ''}`} />{t('common.refresh')}
          </button>
          {platform && <>
            <button type="button" onClick={() => void exportAudit('json')} className="inline-flex items-center gap-2 rounded-md border border-[var(--sl-border-strong)] px-3 py-2 text-xs"><Download className="h-3.5 w-3.5" />{t('users.exportAuditJson')}</button>
            <button type="button" onClick={() => void exportAudit('csv')} className="inline-flex items-center gap-2 rounded-md border border-[var(--sl-border-strong)] px-3 py-2 text-xs"><Download className="h-3.5 w-3.5" />{t('users.exportAuditCsv')}</button>
          </>}
          <button type="button" onClick={() => { setCreating(true); setFormError(''); }} className="inline-flex items-center gap-2 rounded-md bg-[var(--sl-accent)] px-3 py-2 text-xs font-semibold text-white">
            <UserPlus className="h-3.5 w-3.5" />{t('users.create')}
          </button>
        </div>
      </div>

      <section className="sl-card rounded-lg p-4">
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <label className="text-xs space-y-1"><span>{t('users.search')}</span><input value={search} onChange={(e) => { setOffset(0); setSearch(e.target.value); }} className="w-full rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-2.5 py-2" /></label>
          <label className="text-xs space-y-1"><span>{t('users.role')}</span><input value={role} onChange={(e) => { setOffset(0); setRole(e.target.value); }} className="w-full rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-2.5 py-2" /></label>
          <label className="text-xs space-y-1"><span>{t('users.status')}</span><select value={active} onChange={(e) => { setOffset(0); setActive(e.target.value); }} className="w-full rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-2.5 py-2"><option value="">{t('users.allStatuses')}</option><option value="true">{t('users.active')}</option><option value="false">{t('users.disabled')}</option></select></label>
          {platform && <label className="text-xs space-y-1"><span>{t('users.tenant')}</span><select value={tenant} onChange={(e) => { setOffset(0); setTenant(e.target.value); }} className="w-full rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-2.5 py-2"><option value="">{t('users.allTenants')}</option>{(tenantsQuery.data?.items ?? []).map((id) => <option key={id} value={id}>{id}</option>)}</select></label>}
          <label className="text-xs space-y-1"><span>{t('users.sort')}</span><select value={sort} onChange={(e) => { setOffset(0); setSort(e.target.value as typeof sort); }} className="w-full rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-2.5 py-2"><option value="username">{t('users.username')}</option><option value="created_at">{t('users.created')}</option><option value="updated_at">{t('users.updated')}</option></select></label>
          <label className="text-xs space-y-1"><span>{t('users.direction')}</span><select value={direction} onChange={(e) => { setOffset(0); setDirection(e.target.value as typeof direction); }} className="w-full rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-2.5 py-2"><option value="asc">{t('users.ascending')}</option><option value="desc">{t('users.descending')}</option></select></label>
        </div>
      </section>

      {actionError && <p role="alert" className="text-sm text-[var(--sl-crimson)]">{actionError}</p>}
      {usersQuery.isError && <p role="alert" className="text-sm text-[var(--sl-crimson)]">{usersQuery.error.message}</p>}
      {usersQuery.isLoading ? <div className="sl-card rounded-lg p-8 text-center text-sm">{t('users.loading')}</div> : (
        <section className="sl-card overflow-hidden rounded-lg">
          <div className="overflow-x-auto">
            <table className="w-full min-w-[900px] text-left text-xs">
              <thead className="bg-[var(--sl-surface)] text-[var(--sl-ink-muted)]"><tr>{['username', 'tenant', 'roles', 'scopes', 'status', 'lastLogin', 'created', 'updated', 'actions'].map((key) => <th key={key} className="px-3 py-3 font-semibold">{t(`users.${key}` as never)}</th>)}</tr></thead>
              <tbody>{items.map((user) => <tr key={user.id} className="border-t border-[var(--sl-border)] align-top">
                <td className="px-3 py-3 font-semibold">{user.username}{user.must_change_password && <span className="ml-2 rounded bg-[var(--sl-amber-soft)] px-1.5 py-0.5 text-[10px] text-[var(--sl-amber)]">{t('users.mustChange')}</span>}</td>
                <td className="px-3 py-3 font-mono">{user.tenant_id}</td>
                <td className="px-3 py-3">{user.roles.join(', ') || '—'}</td>
                <td className="px-3 py-3">{user.org_scopes.join(', ') || '—'}</td>
                <td className="px-3 py-3">{user.is_active ? t('users.active') : t('users.disabled')}</td>
                <td className="px-3 py-3">{user.last_login_at ? new Date(user.last_login_at).toLocaleString() : t('users.never')}</td>
                <td className="px-3 py-3">{new Date(user.created_at).toLocaleDateString()}</td>
                <td className="px-3 py-3">{new Date(user.updated_at).toLocaleDateString()}</td>
                <td className="px-3 py-3"><div className="flex flex-wrap gap-1.5">
                  {user.username === caller?.user_id ? <span className="text-[var(--sl-ink-muted)]">{t('users.selfReadOnly')}</span> : <>
                    <button type="button" onClick={() => { setEditing(user); setFormError(''); }} className="rounded border border-[var(--sl-border-strong)] px-2 py-1">{t('common.edit')}</button>
                    <button type="button" onClick={() => resetPassword(user)} className="rounded border border-[var(--sl-border-strong)] p-1.5" aria-label={t('users.resetPassword')} title={t('users.resetPassword')}><KeyRound className="h-3.5 w-3.5" /></button>
                    <button type="button" onClick={() => revokeSessions(user)} className="rounded border border-[var(--sl-border-strong)] p-1.5" aria-label={t('users.revokeSessions')} title={t('users.revokeSessions')}><ShieldCheck className="h-3.5 w-3.5" /></button>
                    <button type="button" onClick={() => setAuditUser(user)} className="rounded border border-[var(--sl-border-strong)] px-2 py-1">{t('users.history')}</button>
                  </>}
                </div></td>
              </tr>)}</tbody>
            </table>
          </div>
          {!items.length && <div className="p-8 text-center text-sm text-[var(--sl-ink-muted)]"><Users className="mx-auto mb-2 h-5 w-5" />{t('users.empty')}</div>}
          <footer className="flex items-center justify-between border-t border-[var(--sl-border)] px-3 py-2 text-xs text-[var(--sl-ink-muted)]"><span>{total ? `${offset + 1}–${Math.min(total, offset + items.length)} / ${total}` : '0'}</span><div className="flex gap-2"><button disabled={!offset} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))} className="rounded border px-2 py-1 disabled:opacity-40">{t('users.previous')}</button><button disabled={offset + PAGE_SIZE >= total} onClick={() => setOffset(offset + PAGE_SIZE)} className="rounded border px-2 py-1 disabled:opacity-40">{t('users.next')}</button></div></footer>
        </section>
      )}

      {(creating || editing) && (
        <div className="fixed inset-0 z-50 flex items-start justify-center overflow-y-auto bg-black/50 p-4 sm:items-center" role="presentation">
          <section role="dialog" aria-modal="true" aria-labelledby="user-form-title" className="sl-card w-full max-w-xl rounded-xl p-5 shadow-2xl">
            <div className="mb-4 flex items-center justify-between"><h3 id="user-form-title" className="font-bold">{creating ? t('users.createTitle') : t('users.editTitle')}</h3><button type="button" onClick={() => { setCreating(false); setEditing(null); }} aria-label={t('common.close')}><X className="h-4 w-4" /></button></div>
            <form onSubmit={creating ? handleCreate : handleUpdate} className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <label className="space-y-1 text-xs"><span>{t('users.username')}</span><input name="username" required minLength={3} maxLength={64} defaultValue={editing?.username ?? ''} readOnly={Boolean(editing)} className="w-full rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-2.5 py-2" /></label>
              {creating && <label className="space-y-1 text-xs"><span>{t('users.temporaryPassword')}</span><input name="password" required minLength={12} maxLength={256} type="password" autoComplete="new-password" className="w-full rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-2.5 py-2" /></label>}
              {platform && <label className="space-y-1 text-xs"><span>{t('users.tenant')}</span><input name="tenant_id" required defaultValue={editing?.tenant_id ?? ''} list="known-tenants" className="w-full rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-2.5 py-2" /><datalist id="known-tenants">{(tenantsQuery.data?.items ?? []).map((id) => <option key={id} value={id} />)}</datalist>{creating && <span className="text-[var(--sl-ink-muted)]">{t('users.newTenantConfirm')}</span>}</label>}
              <TagListField name="roles" label={t('users.roleList')} initialValue={editing?.roles ?? ['analyst']} hint={t('users.roleHint')} />
              <TagListField name="org_scopes" label={t('users.scopeList')} initialValue={editing?.org_scopes ?? []} />
              {editing && <label className="flex items-center gap-2 text-xs"><input name="is_active" type="checkbox" defaultChecked={editing.is_active} />{t('users.active')}</label>}
              <label className="space-y-1 text-xs sm:col-span-2"><span>{t('users.reasonOptional')}</span><input name="reason" minLength={10} maxLength={500} className="w-full rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-2.5 py-2" /></label>
              {formError && <p role="alert" className="sm:col-span-2 text-sm text-[var(--sl-crimson)]">{formError}</p>}
              <div className="flex justify-end gap-2 sm:col-span-2"><button type="button" onClick={() => { setCreating(false); setEditing(null); }} className="rounded border border-[var(--sl-border-strong)] px-3 py-2 text-xs">{t('common.cancel')}</button><button type="submit" disabled={createMutation.isPending || updateMutation.isPending} className="rounded bg-[var(--sl-accent)] px-3 py-2 text-xs font-semibold text-white disabled:opacity-50">{t('common.save')}</button></div>
            </form>
          </section>
        </div>
      )}

      {auditUser && <div className="fixed inset-0 z-50 flex justify-end bg-black/40" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) setAuditUser(null); }}><aside role="dialog" aria-modal="true" aria-label={t('users.history')} className="sl-card h-full w-full max-w-xl overflow-y-auto p-5 shadow-2xl"><div className="mb-4 flex justify-between"><h3 className="font-bold">{t('users.history')}: {auditUser.username}</h3><button type="button" onClick={() => setAuditUser(null)} aria-label={t('common.close')}><X className="h-4 w-4" /></button></div>{auditQuery.isLoading ? <p>{t('users.loading')}</p> : auditQuery.isError ? <p role="alert">{auditQuery.error.message}</p> : <div className="space-y-2">{(auditQuery.data?.items ?? []).map((event) => <article key={event.event_id} className="rounded border border-[var(--sl-border)] p-3 text-xs"><div className="flex justify-between gap-2"><b>{event.action}</b><time>{new Date(event.created_at).toLocaleString()}</time></div><p className="mt-1 text-[var(--sl-ink-muted)]">{event.actor_user_id} · {event.reason || '—'}</p></article>)}{!auditQuery.data?.items.length && <p className="text-sm text-[var(--sl-ink-muted)]">{t('users.noHistory')}</p>}</div>}</aside></div>}
    </div>
  );
}
