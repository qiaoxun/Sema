import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { UsersPage } from '../pages/UsersPage';
import { TagListField } from '../components/users/TagListField';

const mocks = vi.hoisted(() => ({
  caller: {
    tenant_id: 'tenant-a', user_id: 'manager', roles: ['admin'], org_scopes: [],
    allow_unbounded_partition_scan: false, can_view_compiled_sql: true,
    trace_id: 'tr_test', is_admin: true, is_platform_admin: false,
  },
  users: {
    items: [{
      id: '00000000-0000-0000-0000-000000000001', username: 'alice', tenant_id: 'tenant-a',
      roles: ['analyst'], org_scopes: ['apac'], is_active: true, must_change_password: true,
      version: 1, last_login_at: null, created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z',
    }], total: 1, limit: 25, offset: 0,
  },
  list: vi.fn(), tenants: vi.fn(), exportJson: vi.fn(), exportCsv: vi.fn(), create: vi.fn(), update: vi.fn(), reset: vi.fn(), revoke: vi.fn(), audit: vi.fn(),
}));

vi.mock('../lib/auth', () => ({ useAuth: () => ({ caller: mocks.caller }) }));
vi.mock('../lib/i18n', () => ({ useI18n: () => ({ t: (key: string) => key }) }));
vi.mock('../lib/adminApi', () => ({
  adminKeys: {
    users: (params: unknown) => ['admin', 'users', params],
    tenants: () => ['admin', 'users', 'tenants'],
    userAudit: (id: string) => ['admin', 'users', id, 'audit'],
  },
  exportUserAdminAudit: mocks.exportJson,
  exportUserAdminAuditCsv: mocks.exportCsv,
  queryManagedUsers: mocks.list,
  queryUserTenants: mocks.tenants,
  queryUserAdminAudit: mocks.audit,
  createManagedUser: mocks.create,
  updateManagedUser: mocks.update,
  resetManagedUserPassword: mocks.reset,
  revokeManagedUserSessions: mocks.revoke,
}));

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}><UsersPage /></QueryClientProvider>);
}

beforeEach(() => {
  mocks.list.mockResolvedValue(mocks.users);
  mocks.tenants.mockResolvedValue({ items: ['tenant-a', 'tenant-b'] });
  mocks.audit.mockResolvedValue({ items: [], total: 0, limit: 25, offset: 0 });
  mocks.create.mockReset();
  mocks.update.mockReset();
  mocks.reset.mockReset();
  mocks.revoke.mockReset();
  mocks.caller.is_platform_admin = false;
});

describe('UsersPage', () => {
  it('shows scoped user records and forced-password state', async () => {
    renderPage();
    expect(await screen.findByText('alice')).toBeInTheDocument();
    expect(screen.getByText('users.mustChange')).toBeInTheDocument();
    expect(mocks.list).toHaveBeenCalledWith(expect.objectContaining({ tenant_id: undefined, limit: 25 }));
  });

  it('allows adding and removing roles and organization-scope tags', async () => {
    render(<TagListField name="roles" label="Roles" initialValue={["analyst"]} />);
    const input = screen.getByRole('textbox', { name: 'Roles' });
    fireEvent.change(input, { target: { value: 'auditor' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    expect(screen.getByDisplayValue('analyst,auditor')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'users.removeTag auditor' }));
    expect(screen.getByDisplayValue('analyst')).toBeInTheDocument();
  });
});
