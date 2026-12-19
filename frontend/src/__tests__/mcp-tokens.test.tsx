import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { setStoredToken, type McpTokenRecord } from '../lib/api';
import { AuthProvider } from '../lib/auth';
import { I18nProvider } from '../lib/i18n';
import { ThemeProvider } from '../lib/theme';

function renderConsole(initialEntries: string[] = ['/tokens']) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  });

  return render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider>
        <I18nProvider>
          <AuthProvider>
            <MemoryRouter initialEntries={initialEntries}>
              <App />
            </MemoryRouter>
          </AuthProvider>
        </I18nProvider>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

const ADMIN_CALLER = {
  tenant_id: 'tenant_a',
  user_id: 'alice',
  roles: ['admin'],
  org_scopes: [],
  allow_unbounded_partition_scan: false,
  can_view_compiled_sql: true,
  trace_id: 'tr_test',
  is_admin: true,
  is_platform_admin: false,
  must_change_password: false,
};

const EXISTING_TOKEN: McpTokenRecord = {
  id: '11111111-1111-1111-1111-111111111111',
  name: 'BI Assistant',
  tenant_id: 'tenant_a',
  subject: 'agent-bi',
  roles: ['analyst'],
  org_scopes: ['east'],
  token_prefix: '...abcd1234',
  expires_at: '2027-01-19T00:00:00Z',
  created_by: 'alice',
  created_at: '2026-12-19T00:00:00Z',
  revoked_at: null,
  revoked_by: null,
  last_used_at: null,
  status: 'active',
};

describe('McpTokensPage', () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    localStorage.setItem('sl_locale', 'en-US');
    setStoredToken('admin-jwt');
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    setStoredToken(null);
    localStorage.clear();
  });

  it('lists tokens, creates a new token with one-time reveal snippets, and revokes a token', async () => {
    const user = userEvent.setup();
    let tokens: McpTokenRecord[] = [EXISTING_TOKEN];

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse(ADMIN_CALLER);
      }
      if (url.endsWith('/api/v1/admin/mcp-tokens/options')) {
        return jsonResponse({
          allowed_roles: ['viewer', 'analyst', 'auditor', 'admin'],
          default_tenant_id: 'tenant_a',
          can_select_tenant: false,
          hs256_enabled: true,
        });
      }
      if (url.includes('/api/v1/admin/mcp-tokens') && (!init?.method || init.method === 'GET')) {
        return jsonResponse({ items: tokens, total: tokens.length, limit: 100, offset: 0 });
      }
      if (url.endsWith('/api/v1/admin/mcp-tokens') && init?.method === 'POST') {
        const body = JSON.parse(String(init.body));
        expect(body.name).toBe('Ops Bot');
        expect(body.subject).toBe('agent-ops');
        expect(body.expires_in).toBe('never');
        const createdRecord = {
          ...EXISTING_TOKEN,
          id: '22222222-2222-2222-2222-222222222222',
          name: 'Ops Bot',
          subject: 'agent-ops',
          token_prefix: '...xyz99999',
          expires_at: null,
        };
        tokens = [createdRecord, ...tokens];
        return jsonResponse(
          { token: 'eyJhbGciOiJIUzI1NiJ9.payload.sigxyz99999', record: createdRecord },
          201,
        );
      }
      if (url.endsWith('/revoke') && init?.method === 'POST') {
        tokens = tokens.map((item) =>
          url.includes(item.id)
            ? { ...item, status: 'revoked', revoked_at: '2026-12-19T12:00:00Z', revoked_by: 'alice' }
            : item,
        );
        return jsonResponse(tokens[0]);
      }
      return jsonResponse({ detail: `Unexpected ${url}` }, 404);
    });
    globalThis.fetch = fetchMock as typeof fetch;

    renderConsole(['/tokens']);

    expect(await screen.findByText('BI Assistant')).toBeInTheDocument();
    expect(screen.getByText('...abcd1234')).toBeInTheDocument();

    // Create flow with "never" expiry warning.
    await user.click(screen.getByRole('button', { name: 'Generate MCP Token' }));
    await user.type(screen.getByLabelText('Token Name'), 'Ops Bot');
    await user.type(screen.getByLabelText('Subject (sub)'), 'agent-ops');
    await user.selectOptions(screen.getByLabelText('Expiration'), 'never');
    expect(screen.getByText(/Never-expiring tokens increase blast radius/)).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Generate Token' }));

    // Reveal modal shows raw JWT and config tabs.
    expect(await screen.findByText('Token Created — Copy It Now')).toBeInTheDocument();
    expect(screen.getByText('eyJhbGciOiJIUzI1NiJ9.payload.sigxyz99999')).toBeInTheDocument();
    expect(screen.getByText(/"mcpServers"/)).toBeInTheDocument();
    expect(screen.getByText(/http:\/\/localhost:3000\/mcp/)).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Stdio Proxy MCP' }));
    expect(screen.getByText(/semantic-layer-mcp/)).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'I Saved It, Close' }));

    // Revoke flow.
    await waitFor(() => {
      expect(screen.getByText('Ops Bot')).toBeInTheDocument();
    });
    const revokeButtons = screen.getAllByRole('button', { name: 'Revoke' });
    await user.click(revokeButtons[0]);
    await user.click(screen.getByRole('button', { name: 'Revoke Token' }));

    await waitFor(() => {
      const table = screen.getByRole('table');
      expect(within(table).getByText('Revoked')).toBeInTheDocument();
    });
  });

  it('blocks non-admin callers from /tokens', async () => {
    const fetchMock = vi.fn(async () =>
      jsonResponse({
        ...ADMIN_CALLER,
        roles: ['viewer'],
        is_admin: false,
      }),
    );
    globalThis.fetch = fetchMock as typeof fetch;

    renderConsole(['/tokens']);
    expect(await screen.findByText('Administrator Access Required')).toBeInTheDocument();
  });

  it('renders a tenant selector for platform admins in the filter bar and create modal', async () => {
    const user = userEvent.setup();
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse({ ...ADMIN_CALLER, tenant_id: 'default', is_platform_admin: true });
      }
      if (url.endsWith('/api/v1/admin/mcp-tokens/options')) {
        return jsonResponse({
          allowed_roles: ['viewer', 'analyst', 'admin', 'platform_admin'],
          default_tenant_id: 'default',
          can_select_tenant: true,
          hs256_enabled: true,
        });
      }
      if (url.endsWith('/api/v1/admin/users/tenants')) {
        return jsonResponse({ items: ['default', 'tenant_a', 'tenant_b'] });
      }
      if (url.includes('/api/v1/admin/mcp-tokens') && (!init?.method || init.method === 'GET')) {
        return jsonResponse({ items: [EXISTING_TOKEN], total: 1, limit: 100, offset: 0 });
      }
      if (url.endsWith('/api/v1/admin/mcp-tokens') && init?.method === 'POST') {
        const body = JSON.parse(String(init.body));
        expect(body.tenant_id).toBe('tenant_b');
        return jsonResponse(
          {
            token: 'eyJhbGciOiJIUzI1NiJ9.payload.sigtenantb',
            record: { ...EXISTING_TOKEN, tenant_id: 'tenant_b' },
          },
          201,
        );
      }
      return jsonResponse({ detail: `Unexpected ${url}` }, 404);
    });
    globalThis.fetch = fetchMock as typeof fetch;

    renderConsole(['/tokens']);
    expect(await screen.findByText('BI Assistant')).toBeInTheDocument();

    const filterSelect = await screen.findByRole('combobox', { name: 'Tenant' });
    await waitFor(() => {
      expect(within(filterSelect).getByRole('option', { name: 'tenant_b' })).toBeInTheDocument();
    });

    await user.click(screen.getByRole('button', { name: 'Generate MCP Token' }));
    const tenantSelect = screen.getByLabelText('Tenant ID');
    expect(tenantSelect.tagName).toBe('SELECT');
    await user.selectOptions(tenantSelect, 'tenant_b');
    await user.type(screen.getByLabelText('Token Name'), 'Tenant B Bot');
    await user.type(screen.getByLabelText('Subject (sub)'), 'agent-b');
    await user.click(screen.getByRole('button', { name: 'Generate Token' }));

    expect(await screen.findByText('Token Created — Copy It Now')).toBeInTheDocument();
  });
});
