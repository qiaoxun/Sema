import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { AuthProvider } from '../lib/auth';
import { I18nProvider } from '../lib/i18n';
import { ThemeProvider } from '../lib/theme';

function renderConsole(initialEntries: string[] = ['/']) {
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

function jsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      'Content-Type': 'application/json',
      ...headers,
    },
  });
}

describe('Auth, i18n, Theme, AppShell & Overview', () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    document.documentElement.classList.remove('dark');
    document.documentElement.lang = 'zh-CN';
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('renders LoginPage on 401 and switches locale cleanly between zh-CN and en-US', async () => {
    const user = userEvent.setup();
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse(
          { error_code: 'UNAUTHORIZED', message: 'Authentication required' },
          401,
          { 'X-Trace-Id': 'trace-anon-001' },
        );
      }
      return jsonResponse({ detail: 'not found' }, 404);
    });

    renderConsole(['/']);

    expect(await screen.findByText('语义层控制台登录')).toBeInTheDocument();
    expect(localStorage.getItem('sl_locale')).toBeNull();

    const localeBtn = screen.getByRole('button', { name: /切换语言|Switch language/i });
    await user.click(localeBtn);

    expect(await screen.findByText('SemanticLayer Console Sign In')).toBeInTheDocument();
    expect(localStorage.getItem('sl_locale')).toBe('en-US');

    await user.click(screen.getByRole('button', { name: /切换语言|Switch language/i }));
    expect(await screen.findByText('语义层控制台登录')).toBeInTheDocument();
    expect(localStorage.getItem('sl_locale')).toBe('zh-CN');
  });

  it('hydrates admin caller on Bearer token login and displays health, counts, and X-Trace-Id telemetry', async () => {
    const user = userEvent.setup();
    localStorage.setItem('sl_locale', 'en-US');

    const adminCaller = {
      tenant_id: 'acme',
      user_id: 'alice-admin',
      roles: ['admin', 'analyst'],
      org_scopes: ['apac'],
      allow_unbounded_partition_scan: false,
      can_view_compiled_sql: true,
      trace_id: 'trace-admin-900',
      is_admin: true,
      is_platform_admin: false,
    };

    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      const headers = new Headers(
        init?.headers ?? (input instanceof Request ? input.headers : undefined),
      );

      if (url.endsWith('/api/v1/auth/me')) {
        const authHeader = headers.get('Authorization');
        if (authHeader === 'Bearer valid-jwt-token') {
          return jsonResponse(adminCaller, 200, { 'X-Trace-Id': 'trace-admin-900' });
        }
        return jsonResponse({ detail: 'Missing credentials' }, 401);
      }

      if (url.endsWith('/healthz')) {
        return jsonResponse({ status: 'ok' }, 200, { 'X-Trace-Id': 'trace-health-1' });
      }
      if (url.endsWith('/readyz')) {
        return jsonResponse({ status: 'ready' }, 200, { 'X-Trace-Id': 'trace-ready-2' });
      }
      if (url.endsWith('/api/v1/admin/datasources')) {
        return jsonResponse(
          [
            {
              id: '11111111-1111-1111-1111-111111111111',
              name: 'pg_wh',
              tenant_id: 'acme',
              dialect: 'postgresql',
              host: 'db.internal',
              port: 5432,
              database_name: 'analytics',
              username: 'ro_user',
              secret_kid: 'k1',
              ssl_mode: 'require',
              pool_config: {},
              max_limit_rows: 500,
              query_timeout_sec: 30,
              config_hash: 'abc',
              created_at: '2026-12-17T00:00:00Z',
              updated_at: '2026-12-17T00:00:00Z',
            },
            {
              id: '22222222-2222-2222-2222-222222222222',
              name: 'ch_wh',
              tenant_id: 'acme',
              dialect: 'clickhouse',
              host: 'ch.internal',
              port: 8123,
              database_name: 'metrics',
              username: 'ro_user',
              secret_kid: 'k1',
              ssl_mode: 'require',
              pool_config: {},
              max_limit_rows: 500,
              query_timeout_sec: 30,
              config_hash: 'def',
              created_at: '2026-12-17T00:00:00Z',
              updated_at: '2026-12-17T00:00:00Z',
            },
          ],
          200,
          { 'X-Trace-Id': 'trace-ds-333' },
        );
      }
      if (url.endsWith('/api/v1/admin/models')) {
        return jsonResponse(
          [
            {
              domain: 'commerce',
              display_name: 'Commerce',
              tenant_id: 'acme',
              datasource_id: '11111111-1111-1111-1111-111111111111',
              datasource_name: 'pg_wh',
              published_version_id: '33333333-3333-3333-3333-333333333333',
              version_num: 4,
              checksum_sha256: 'deadbeef',
              updated_at: '2026-12-17T00:00:00Z',
            },
          ],
          200,
          { 'X-Trace-Id': 'trace-models-444' },
        );
      }
      if (url.includes('/api/v1/admin/audit/queries')) {
        return jsonResponse(
          {
            items: [],
            total: 42,
            limit: 5,
            offset: 0,
          },
          200,
          { 'X-Trace-Id': 'trace-audit-777' },
        );
      }

      return jsonResponse({ detail: `Unhandled ${url}` }, 404);
    });

    renderConsole(['/']);

    await user.click(await screen.findByTestId('login-tab-token'));
    const tokenInput = await screen.findByLabelText(/Bearer JWT Token/i);
    await user.type(tokenInput, 'valid-jwt-token');
    await user.click(screen.getByRole('button', { name: /Sign In/i }));

    await waitFor(() => {
      expect(screen.getByText('alice-admin')).toBeInTheDocument();
    });

    expect(sessionStorage.getItem('sl_bearer_token')).toBe('valid-jwt-token');
    expect(screen.getAllByText(/acme/i).length).toBeGreaterThan(0);
    expect(screen.getByText(/SQL: VISIBLE/i)).toBeInTheDocument();

    // Admin nav links are visible inside Primary navigation
    const primaryNav = screen.getByRole('navigation', { name: 'Primary' });
    expect(within(primaryNav).getByRole('link', { name: /Overview/i })).toBeInTheDocument();
    expect(within(primaryNav).getByRole('link', { name: /DataSources/i })).toBeInTheDocument();
    expect(within(primaryNav).getByRole('link', { name: /Modeling Studio/i })).toBeInTheDocument();
    expect(within(primaryNav).getByRole('link', { name: /Agent Sandbox/i })).toBeInTheDocument();
    expect(within(primaryNav).getByRole('link', { name: /Ask the Agent/i })).toHaveAttribute('href', '/agent');
    expect(within(primaryNav).getByRole('link', { name: /Query Audit/i })).toBeInTheDocument();

    // Overview health + counters
    await waitFor(() => {
      expect(screen.getByTestId('healthz-status')).toHaveTextContent(/ok/i);
      expect(screen.getByTestId('readyz-status')).toHaveTextContent(/ready/i);
      expect(screen.getByTestId('metric-datasources-count')).toHaveTextContent('2');
      expect(screen.getByTestId('metric-domains-count')).toHaveTextContent('1');
      expect(screen.getByTestId('metric-audit-count')).toHaveTextContent('42');
    });

    // X-Trace-Id telemetry badge reflects latest header
    await waitFor(() => {
      expect(screen.getByTestId('trace-id-pill')).toHaveTextContent(/trace-/i);
    });

    // Theme toggle persists .dark on <html>
    const themeBtn = screen.getByRole('button', { name: /Toggle theme|切换主题/i });
    await user.click(themeBtn);
    expect(document.documentElement.classList.contains('dark')).toBe(true);
    expect(localStorage.getItem('sl_theme')).toBe('dark');

    // Sign out clears token and returns to LoginPage
    await user.click(screen.getByRole('button', { name: /Sign Out/i }));
    expect(await screen.findByText('SemanticLayer Console Sign In')).toBeInTheDocument();
    expect(sessionStorage.getItem('sl_bearer_token')).toBeNull();

    expect(fetchMock).toHaveBeenCalled();
  });

  it('hides admin navigation links and avoids admin API calls for non-admin callers while keeping /playground', async () => {
    localStorage.setItem('sl_locale', 'en-US');
    sessionStorage.setItem('sl_bearer_token', 'analyst-token');

    const analystCaller = {
      tenant_id: 'acme',
      user_id: 'bob-analyst',
      roles: ['analyst'],
      org_scopes: ['eu'],
      allow_unbounded_partition_scan: false,
      can_view_compiled_sql: false,
      trace_id: 'trace-analyst-101',
      is_admin: false,
      is_platform_admin: false,
    };

    const requestedUrls: string[] = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      requestedUrls.push(url);
      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse(analystCaller, 200, { 'X-Trace-Id': 'trace-analyst-101' });
      }
      if (url.endsWith('/healthz')) {
        return jsonResponse({ status: 'ok' }, 200);
      }
      if (url.endsWith('/readyz')) {
        return jsonResponse({ status: 'ready' }, 200);
      }
      return jsonResponse({ detail: 'forbidden' }, 403);
    });

    renderConsole(['/']);

    await waitFor(() => {
      expect(screen.getByText('bob-analyst')).toBeInTheDocument();
    });

    expect(screen.getByText(/SQL: MASKED/i)).toBeInTheDocument();
    const primaryNav = screen.getByRole('navigation', { name: 'Primary' });
    expect(within(primaryNav).getByRole('link', { name: /Overview/i })).toBeInTheDocument();
    expect(within(primaryNav).getByRole('link', { name: /Agent Sandbox/i })).toBeInTheDocument();
    expect(within(primaryNav).getByRole('link', { name: /Ask the Agent/i })).toBeInTheDocument();

    expect(within(primaryNav).queryByRole('link', { name: /DataSources/i })).not.toBeInTheDocument();
    expect(within(primaryNav).queryByRole('link', { name: /Modeling Studio/i })).not.toBeInTheDocument();
    expect(within(primaryNav).queryByRole('link', { name: /Query Audit/i })).not.toBeInTheDocument();

    // Ensure no admin endpoints were called for non-admin
    expect(requestedUrls.some((u) => u.includes('/api/v1/admin/'))).toBe(false);
  });

  it('signs in with username and password via POST /api/v1/auth/login and surfaces auth errors', async () => {
    const user = userEvent.setup();
    localStorage.setItem('sl_locale', 'en-US');

    const adminCaller = {
      tenant_id: 'default',
      user_id: 'admin',
      roles: ['admin', 'platform_admin'],
      org_scopes: [],
      allow_unbounded_partition_scan: true,
      can_view_compiled_sql: true,
      trace_id: 'trace-pw-login-1',
      is_admin: true,
      is_platform_admin: true,
    };

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse({ detail: 'Missing credentials' }, 401);
      }
      if (url.endsWith('/api/v1/auth/login')) {
        const parsed = JSON.parse(String(init?.body ?? '{}')) as { username?: string; password?: string };
        if (parsed.username === 'admin' && parsed.password === 'local-console-change-2026') {
          return jsonResponse(
            {
              access_token: 'issued-jwt-from-login',
              token_type: 'bearer',
              expires_in: 28800,
              caller: adminCaller,
            },
            200,
            { 'X-Trace-Id': 'trace-pw-login-1' },
          );
        }
        return jsonResponse(
          {
            detail: {
              error_code: 'INVALID_CREDENTIALS',
              message: 'Invalid username or password',
            },
          },
          401,
        );
      }
      if (url.endsWith('/healthz')) {
        return jsonResponse({ status: 'ok' }, 200);
      }
      if (url.endsWith('/readyz')) {
        return jsonResponse({ status: 'ready' }, 200);
      }
      if (url.endsWith('/api/v1/admin/datasources') || url.endsWith('/api/v1/admin/models')) {
        return jsonResponse([], 200);
      }
      if (url.includes('/api/v1/admin/audit/queries')) {
        return jsonResponse({ items: [], total: 0, limit: 5, offset: 0 }, 200);
      }
      return jsonResponse({ detail: `Unhandled ${url}` }, 404);
    });

    renderConsole(['/']);

    const usernameInput = await screen.findByLabelText(/Username/i);
    const passwordInput = screen.getByLabelText('Password', { selector: 'input' });

    await user.type(usernameInput, 'admin');
    await user.type(passwordInput, 'wrong-password');
    await user.click(screen.getByRole('button', { name: /Sign In/i }));

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'INVALID_CREDENTIALS: Invalid username or password',
    );
    expect(sessionStorage.getItem('sl_bearer_token')).toBeNull();

    await user.clear(passwordInput);
    await user.type(passwordInput, 'local-console-change-2026');
    await user.click(screen.getByRole('button', { name: /Sign In/i }));

    await waitFor(() => {
      expect(screen.getByText('admin')).toBeInTheDocument();
    });
    expect(sessionStorage.getItem('sl_bearer_token')).toBe('issued-jwt-from-login');
  });
});
