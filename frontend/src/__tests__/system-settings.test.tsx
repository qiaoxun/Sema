import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { setStoredToken } from '../lib/api';
import { AuthProvider } from '../lib/auth';
import { I18nProvider } from '../lib/i18n';
import { ThemeProvider } from '../lib/theme';

function renderConsole(initialEntries: string[] = ['/settings']) {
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

const SAMPLE_SNAPSHOT = {
  version: 3,
  updated_at: '2026-12-18T10:00:00Z',
  updated_by: 'admin',
  pending_restart_keys: ['cors_allowed_origins'],
  items: [
    {
      key: 'embed_base_url',
      category: 'retrieval',
      value_type: 'string',
      apply_mode: 'hot',
      description: 'OpenAI-compatible embedding API base URL.',
      secret: false,
      editable: true,
      value: 'http://localhost:8080/v1',
      env_default: 'http://localhost:8080/v1',
      configured: true,
      modified: false,
      restart_pending: false,
      options: [],
      min_value: null,
      max_value: null,
    },
    {
      key: 'search_w_vec',
      category: 'retrieval',
      value_type: 'float',
      apply_mode: 'hot',
      description: 'Hybrid search weight for vector similarity.',
      secret: false,
      editable: true,
      value: 0.6,
      env_default: 0.6,
      configured: true,
      modified: false,
      restart_pending: false,
      options: [],
      min_value: 0,
      max_value: 1,
    },
    {
      key: 'embed_api_key',
      category: 'retrieval',
      value_type: 'secret',
      apply_mode: 'hot',
      description: 'Optional Bearer API key for embedding service.',
      secret: true,
      editable: true,
      value: null,
      env_default: null,
      configured: true,
      modified: false,
      restart_pending: false,
      options: [],
      min_value: null,
      max_value: null,
    },
    {
      key: 'exploratory_query_roles',
      category: 'auth',
      value_type: 'string_list',
      apply_mode: 'hot',
      description: 'Roles permitted to execute unverified exploratory aggregation queries.',
      secret: false,
      editable: true,
      value: [],
      env_default: [],
      configured: true,
      modified: false,
      restart_pending: false,
      options: [],
      min_value: null,
      max_value: null,
    },
    {
      key: 'login_token_ttl_sec',
      category: 'auth',
      value_type: 'int',
      apply_mode: 'hot',
      description: 'Lifetime in seconds for local JWT tokens.',
      secret: false,
      editable: true,
      value: 28800,
      env_default: 28800,
      configured: true,
      modified: false,
      restart_pending: false,
      options: [],
      min_value: 60,
      max_value: 604800,
    },
    {
      key: 'cors_allowed_origins',
      category: 'mcp',
      value_type: 'string_list',
      apply_mode: 'restart_required',
      description: 'Allowed CORS browser origins.',
      secret: false,
      editable: true,
      value: ['https://app.example.com'],
      env_default: ['http://localhost:3000'],
      configured: true,
      modified: true,
      restart_pending: true,
      options: [],
      min_value: null,
      max_value: null,
    },
    {
      key: 'jwt_secret',
      category: 'boot',
      value_type: 'secret',
      apply_mode: 'read_only',
      description: 'HS256 JWT signing secret (secret masked).',
      secret: true,
      editable: false,
      value: null,
      env_default: null,
      configured: true,
      modified: false,
      restart_pending: false,
      options: [],
      min_value: null,
      max_value: null,
    },
  ],
};

describe('SystemSettingsPage & PlatformAdminRouteGuard', () => {
  beforeEach(() => {
    localStorage.clear();
    localStorage.setItem('sl_locale', 'en-US');
    sessionStorage.clear();
    setStoredToken('test-token');
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('blocks tenant-only admins from /settings and hides the nav item', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse({
          tenant_id: 'tenant_a',
          user_id: 'tenant-admin',
          roles: ['admin'],
          org_scopes: [],
          allow_unbounded_partition_scan: false,
          can_view_compiled_sql: true,
          trace_id: 'tr_1',
          is_admin: true,
          is_platform_admin: false,
          must_change_password: false,
        });
      }
      return jsonResponse({ detail: 'forbidden' }, 403);
    });

    renderConsole(['/settings']);

    expect(await screen.findByText('Platform Administrator Required')).toBeInTheDocument();
    expect(screen.queryByRole('link', { name: /System Settings/i })).not.toBeInTheDocument();
  });

  it('renders tabs, filters, probes embeddings, and saves changes with audit history', async () => {
    const user = userEvent.setup();
    let capturedPutPayload: Record<string, unknown> | null = null;

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      const method = init?.method ?? 'GET';

      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse({
          tenant_id: 'default',
          user_id: 'admin',
          roles: ['admin', 'platform_admin'],
          org_scopes: [],
          allow_unbounded_partition_scan: true,
          can_view_compiled_sql: true,
          trace_id: 'tr_admin',
          is_admin: true,
          is_platform_admin: true,
          must_change_password: false,
        });
      }
      if (url.endsWith('/api/v1/admin/system-settings') && method === 'GET') {
        return jsonResponse(SAMPLE_SNAPSHOT);
      }
      if (url.endsWith('/api/v1/admin/system-settings') && method === 'PUT') {
        capturedPutPayload = JSON.parse(String(init?.body ?? '{}'));
        return jsonResponse({
          ...SAMPLE_SNAPSHOT,
          version: 4,
          items: SAMPLE_SNAPSHOT.items.map((item) =>
            item.key === 'search_w_vec' ? { ...item, value: 0.75, modified: true } : item,
          ),
        });
      }
      if (url.endsWith('/api/v1/admin/system-settings/test-embedding') && method === 'POST') {
        return jsonResponse({
          ok: true,
          latency_ms: 12.4,
          dimension: 1024,
          error: null,
          error_reason: null,
        });
      }
      if (url.includes('/api/v1/admin/system-settings/audit-events')) {
        return jsonResponse({
          items: [
            {
              event_id: '11111111-1111-1111-1111-111111111111',
              tenant_id: 'default',
              actor_tenant_id: 'default',
              actor_user_id: 'admin',
              target_user_id: null,
              target_username: 'system_settings',
              action: 'system_settings_update',
              before_state: { search_w_vec: 0.6 },
              after_state: { search_w_vec: 0.75 },
              reason: 'Raise vector weight for semantic search evaluation',
              trace_id: 'tr_audit_1',
              outcome: 'success',
              created_at: '2026-12-18T10:05:00Z',
            },
          ],
          total: 1,
          limit: 25,
          offset: 0,
        });
      }
      return jsonResponse({}, 404);
    });

    renderConsole(['/settings']);

    expect(await screen.findByText('Backend Restart Required for Pending Changes')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /System Settings/i })).toBeInTheDocument();
    expect(screen.getByText('v3')).toBeInTheDocument();

    // Probe embedding connectivity
    await user.click(screen.getByRole('button', { name: 'Test Embedding Connection' }));
    expect(await screen.findByText(/Connected · 12.4ms · dim=1024/)).toBeInTheDocument();

    // Search cross-category
    const searchInput = screen.getByLabelText('Filter setting keys or descriptions…');
    await user.type(searchInput, 'login_token_ttl_sec');
    expect(screen.getByDisplayValue('28800')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Clear search' }));

    // Modify search_w_vec and save
    const vecInput = screen.getByLabelText('search_w_vec');
    await user.clear(vecInput);
    await user.type(vecInput, '0.75');

    // Attempt save without long reason -> validation error
    await user.click(screen.getByRole('button', { name: 'Save Settings' }));
    expect(
      await screen.findByText(
        'Enter a reason of at least 10 characters for the immutable audit log.',
      ),
    ).toBeInTheDocument();

    await user.type(
      screen.getByLabelText(/Change Reason/i),
      'Raise vector weight for semantic search',
    );
    await user.click(screen.getByRole('button', { name: 'Save Settings' }));

    await waitFor(() => expect(capturedPutPayload).not.toBeNull());
    expect(capturedPutPayload).toMatchObject({
      version: 3,
      updates: { search_w_vec: 0.75 },
      reset_keys: [],
      secret_updates: {},
      reason: 'Raise vector weight for semantic search',
    });
    expect(await screen.findByText(/System settings saved/)).toBeInTheDocument();

    // Integer fields retain invalid decimal/exponent text rather than truncating it.
    const searchInputAfterSave = screen.getByLabelText('Filter setting keys or descriptions…');
    await user.type(searchInputAfterSave, 'login_token_ttl_sec');
    const ttlInput = screen.getByLabelText('login_token_ttl_sec');
    fireEvent.change(ttlInput, { target: { value: '1e3' } });
    expect(ttlInput).toHaveDisplayValue('1e3');
    await user.type(screen.getByLabelText(/Change Reason/i), 'Reject fractional token lifetime');
    await user.click(screen.getByRole('button', { name: 'Save Settings' }));
    expect(await screen.findByText('login_token_ttl_sec: must be a valid number.')).toBeInTheDocument();
    fireEvent.change(ttlInput, { target: { value: '12.5' } });
    expect(ttlInput).toHaveDisplayValue('12.5');
    await user.click(screen.getByRole('button', { name: 'Save Settings' }));
    expect(await screen.findByText('login_token_ttl_sec: must be a valid number.')).toBeInTheDocument();
    expect(capturedPutPayload).toMatchObject({ updates: { search_w_vec: 0.75 } });
    await user.click(screen.getByRole('button', { name: 'Discard Draft' }));
    await user.click(screen.getByRole('button', { name: 'Clear search' }));

    // The global exploratory capability uses the backend string-list setting exactly.
    await user.click(screen.getByRole('button', { name: 'Auth & RBAC' }));
    const rolesInput = screen.getByLabelText('exploratory_query_roles');
    await user.type(rolesInput, 'analyst{enter}');
    expect(screen.getByText('analyst')).toBeInTheDocument();
    await user.type(screen.getByLabelText(/Change Reason/i), 'Enable analyst exploratory queries');
    await user.click(screen.getByRole('button', { name: 'Save Settings' }));
    await waitFor(() => expect(capturedPutPayload).toMatchObject({
      updates: { exploratory_query_roles: ['analyst'] },
      reason: 'Enable analyst exploratory queries',
    }));

    // Switch to Change History tab
    await user.click(screen.getByRole('button', { name: 'Change History' }));
    expect(
      await screen.findByText('Raise vector weight for semantic search evaluation'),
    ).toBeInTheDocument();
  });
});
