import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import type { CallerIdentity, DatasourcePublic, StoredTableSnapshot } from '../lib/api';
import { AuthProvider } from '../lib/auth';
import { I18nProvider } from '../lib/i18n';
import { ThemeProvider } from '../lib/theme';

function renderConsole(initialEntries: string[] = ['/datasources']) {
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

function makeCaller(overrides: Partial<CallerIdentity> = {}): CallerIdentity {
  return {
    tenant_id: 'acme',
    user_id: 'alice-admin',
    roles: ['admin'],
    org_scopes: [],
    allow_unbounded_partition_scan: false,
    can_view_compiled_sql: true,
    trace_id: 'trace-ds-ui-1',
    is_admin: true,
    is_platform_admin: false,
    ...overrides,
  };
}

function makeDatasource(overrides: Partial<DatasourcePublic> = {}): DatasourcePublic {
  return {
    id: '11111111-1111-1111-1111-111111111111',
    name: 'pg_analytics',
    tenant_id: 'acme',
    dialect: 'postgresql',
    host: 'pg.internal',
    port: 5432,
    database_name: 'warehouse',
    username: 'ro_semantic',
    secret_kid: 'super-secret-kid-never-render',
    ssl_mode: 'require',
    pool_config: {},
    max_limit_rows: 500,
    query_timeout_sec: 30,
    config_hash: 'deadbeef-config-hash-never-render',
    created_at: '2026-12-17T00:00:00Z',
    updated_at: '2026-12-17T01:00:00Z',
    ...overrides,
  };
}

describe('DataSourcesPage & SchemaExplorerDrawer', () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem('sl_locale', 'en-US');
    sessionStorage.setItem('sl_bearer_token', 'admin-jwt');
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('renders datasources cleanly without leaking secrets or sensitive fields', async () => {
    const ds = makeDatasource();
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse(makeCaller());
      }
      if (url.endsWith('/api/v1/admin/datasources')) {
        return jsonResponse([
          {
            ...ds,
            encrypted_secret: 'SHOULD_NEVER_BE_RENDERED',
            password: 'PLAINTEXT_PASSWORD_LEAK',
          },
        ]);
      }
      return jsonResponse({ detail: 'not found' }, 404);
    });

    renderConsole();

    const row = await screen.findByTestId(`datasource-row-${ds.id}`);
    expect(within(row).getByText('pg_analytics')).toBeInTheDocument();
    expect(within(row).getByText('postgresql')).toBeInTheDocument();
    expect(within(row).getByText('pg.internal:5432/warehouse')).toBeInTheDocument();
    expect(within(row).getByText('ro_semantic')).toBeInTheDocument();
    expect(within(row).getByText(/SSL: require/i)).toBeInTheDocument();
    expect(within(row).getByText(/Max Rows: 500/i)).toBeInTheDocument();
    expect(within(row).getByText(/Timeout: 30s/i)).toBeInTheDocument();

    // Zero secret or internal digest leakage
    expect(document.body.textContent).not.toContain('SHOULD_NEVER_BE_RENDERED');
    expect(document.body.textContent).not.toContain('PLAINTEXT_PASSWORD_LEAK');
    expect(document.body.textContent).not.toContain('super-secret-kid-never-render');
    expect(document.body.textContent).not.toContain('deadbeef-config-hash-never-render');
  });

  it('creates and edits a datasource, showing tenant_id only for platform admins', async () => {
    const user = userEvent.setup();
    let currentList: DatasourcePublic[] = [makeDatasource()];
    let createPayloadCaptured: Record<string, unknown> | null = null;
    let updatePayloadCaptured: Record<string, unknown> | null = null;

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      const method = (init?.method ?? 'GET').toUpperCase();

      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse(makeCaller({ is_platform_admin: false }));
      }
      if (url.endsWith('/api/v1/admin/datasources') && method === 'GET') {
        return jsonResponse(currentList);
      }
      if (url.endsWith('/api/v1/admin/datasources') && method === 'POST') {
        createPayloadCaptured = JSON.parse(String(init?.body)) as Record<string, unknown>;
        const created = makeDatasource({
          id: '22222222-2222-2222-2222-222222222222',
          name: String(createPayloadCaptured.name),
          dialect: String(createPayloadCaptured.dialect),
          host: String(createPayloadCaptured.host),
          port: Number(createPayloadCaptured.port),
          database_name: String(createPayloadCaptured.database_name),
          username: String(createPayloadCaptured.username),
        });
        currentList = [...currentList, created];
        return jsonResponse(created, 201);
      }
      if (
        url.endsWith('/api/v1/admin/datasources/11111111-1111-1111-1111-111111111111') &&
        method === 'PUT'
      ) {
        updatePayloadCaptured = JSON.parse(String(init?.body)) as Record<string, unknown>;
        const updated = {
          ...currentList[0],
          host: String(updatePayloadCaptured.host ?? currentList[0].host),
          max_limit_rows: Number(
            updatePayloadCaptured.max_limit_rows ?? currentList[0].max_limit_rows,
          ),
        };
        currentList = [updated, ...currentList.slice(1)];
        return jsonResponse(updated, 200);
      }
      return jsonResponse({ detail: 'not found' }, 404);
    });

    renderConsole();
    await screen.findByText('pg_analytics');

    // Open Create dialog as tenant admin (no tenant_id input)
    await user.click(screen.getByRole('button', { name: /New DataSource/i }));
    const dialog = screen.getByRole('dialog');
    expect(within(dialog).queryByLabelText(/Tenant ID/i)).not.toBeInTheDocument();

    // Dialect default port switching: 5432 -> 3306 -> 9030
    const portInput = within(dialog).getByLabelText(/^Port/i) as HTMLInputElement;
    expect(portInput.value).toBe('5432');

    await user.selectOptions(within(dialog).getByLabelText(/Dialect/i), 'mysql');
    expect(portInput.value).toBe('3306');

    await user.selectOptions(within(dialog).getByLabelText(/Dialect/i), 'doris');
    expect(portInput.value).toBe('9030');

    await user.type(within(dialog).getByLabelText(/^Name/i), 'doris_mart');
    await user.type(within(dialog).getByLabelText(/^Host/i), 'doris-fe.internal');
    await user.type(within(dialog).getByLabelText(/Database Name/i), 'dwd_sales');
    await user.type(within(dialog).getByLabelText(/^Username/i), 'ro_doris');
    await user.type(within(dialog).getByLabelText(/^Password/i), 's3cr3t!');
    await user.click(within(dialog).getByRole('button', { name: /^Create$/i }));

    await waitFor(() => {
      expect(screen.getByText('doris_mart')).toBeInTheDocument();
    });

    expect(createPayloadCaptured).toMatchObject({
      name: 'doris_mart',
      dialect: 'doris',
      host: 'doris-fe.internal',
      port: 9030,
      database_name: 'dwd_sales',
      username: 'ro_doris',
      password: 's3cr3t!',
      ssl_mode: 'require',
      max_limit_rows: 500,
      query_timeout_sec: 30,
    });
    expect(createPayloadCaptured).not.toHaveProperty('tenant_id');

    // Edit existing datasource leaving password blank ("unchanged")
    const firstRow = screen.getByTestId('datasource-row-11111111-1111-1111-1111-111111111111');
    await user.click(within(firstRow).getByRole('button', { name: /^Edit$/i }));

    const editDialog = screen.getByRole('dialog');
    const hostInput = within(editDialog).getByLabelText(/^Host/i);
    await user.clear(hostInput);
    await user.type(hostInput, 'pg-replica.internal');

    const maxRowsInput = within(editDialog).getByLabelText(/Max Limit Rows/i);
    await user.clear(maxRowsInput);
    await user.type(maxRowsInput, '1200');

    await user.click(within(editDialog).getByRole('button', { name: /^Save$/i }));

    await waitFor(() => {
      expect(screen.getByText('pg-replica.internal:5432/warehouse')).toBeInTheDocument();
    });
    expect(updatePayloadCaptured).toMatchObject({
      host: 'pg-replica.internal',
      max_limit_rows: 1200,
    });
    expect(updatePayloadCaptured).not.toHaveProperty('password');
  });

  it('exposes optional tenant_id input in DatasourceFormDialog for platform admins', async () => {
    const user = userEvent.setup();
    let createPayloadCaptured: Record<string, unknown> | null = null;

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      const method = (init?.method ?? 'GET').toUpperCase();

      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse(makeCaller({ is_platform_admin: true, roles: ['platform_admin'] }));
      }
      if (url.endsWith('/api/v1/admin/datasources') && method === 'GET') {
        return jsonResponse([]);
      }
      if (url.endsWith('/api/v1/admin/datasources') && method === 'POST') {
        createPayloadCaptured = JSON.parse(String(init?.body)) as Record<string, unknown>;
        return jsonResponse(
          makeDatasource({
            id: '99999999-9999-9999-9999-999999999999',
            name: String(createPayloadCaptured.name),
            tenant_id: (createPayloadCaptured.tenant_id as string | null) ?? null,
          }),
          201,
        );
      }
      return jsonResponse({ detail: 'not found' }, 404);
    });

    renderConsole();
    await screen.findByText(/No datasources configured/i);

    await user.click(screen.getByRole('button', { name: /New DataSource/i }));
    const dialog = screen.getByRole('dialog');
    const tenantInput = within(dialog).getByLabelText(/Tenant ID/i);
    expect(tenantInput).toBeInTheDocument();

    await user.type(within(dialog).getByLabelText(/^Name/i), 'tenant_b_pg');
    await user.type(within(dialog).getByLabelText(/^Host/i), 'pg-b.internal');
    await user.type(within(dialog).getByLabelText(/Database Name/i), 'analytics_b');
    await user.type(within(dialog).getByLabelText(/^Username/i), 'ro_b');
    await user.type(within(dialog).getByLabelText(/^Password/i), 'pass-b');
    await user.type(tenantInput, 'tenant_beta');

    await user.click(within(dialog).getByRole('button', { name: /^Create$/i }));

    await waitFor(() => {
      expect(createPayloadCaptured).toMatchObject({
        name: 'tenant_b_pg',
        tenant_id: 'tenant_beta',
      });
    });
  });

  it('shows latency and read-only grants on Test success and renders WAREHOUSE_READONLY_VIOLATION on 422', async () => {
    const user = userEvent.setup();
    const dsOk = makeDatasource({
      id: '11111111-1111-1111-1111-111111111111',
      name: 'pg_readonly_ok',
    });
    const dsBad = makeDatasource({
      id: '22222222-2222-2222-2222-222222222222',
      name: 'pg_writable_bad',
    });

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      const method = (init?.method ?? 'GET').toUpperCase();

      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse(makeCaller());
      }
      if (url.endsWith('/api/v1/admin/datasources') && method === 'GET') {
        return jsonResponse([dsOk, dsBad]);
      }
      if (url.endsWith(`/api/v1/admin/datasources/${dsOk.id}/test`) && method === 'POST') {
        return jsonResponse({
          ok: true,
          latency_ms: 14.5,
          read_only: true,
          grants: ['SELECT', 'USAGE'],
          error: null,
        });
      }
      if (url.endsWith(`/api/v1/admin/datasources/${dsBad.id}/test`) && method === 'POST') {
        return jsonResponse(
          {
            detail: {
              error_code: 'WAREHOUSE_READONLY_VIOLATION',
              message: 'Caller has INSERT/UPDATE privileges on warehouse',
            },
          },
          422,
          { 'X-Trace-Id': 'trace-ro-422' },
        );
      }
      return jsonResponse({ detail: 'not found' }, 404);
    });

    renderConsole();

    const okRow = await screen.findByTestId(`datasource-row-${dsOk.id}`);
    const badRow = screen.getByTestId(`datasource-row-${dsBad.id}`);

    await user.click(within(okRow).getByRole('button', { name: /Test Connection/i }));
    const successBanner = await screen.findByTestId(`test-success-${dsOk.id}`);
    expect(successBanner).toHaveTextContent('READ-ONLY');
    expect(successBanner).toHaveTextContent('14.5 ms');
    expect(successBanner).toHaveTextContent('SELECT, USAGE');

    await user.click(within(badRow).getByRole('button', { name: /Test Connection/i }));
    const errorBanner = await screen.findByTestId(`test-error-${dsBad.id}`);
    expect(errorBanner).toHaveAttribute('role', 'alert');
    expect(errorBanner).toHaveTextContent('WAREHOUSE_READONLY_VIOLATION');
    expect(errorBanner).toHaveTextContent('Caller has INSERT/UPDATE privileges on warehouse');
  });

  it('deletes a datasource after confirmation', async () => {
    const user = userEvent.setup();
    let currentList = [makeDatasource()];
    let deletedCalled = false;

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      const method = (init?.method ?? 'GET').toUpperCase();

      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse(makeCaller());
      }
      if (url.endsWith('/api/v1/admin/datasources') && method === 'GET') {
        return jsonResponse(currentList);
      }
      if (
        url.endsWith('/api/v1/admin/datasources/11111111-1111-1111-1111-111111111111') &&
        method === 'DELETE'
      ) {
        deletedCalled = true;
        currentList = [];
        return jsonResponse({
          deleted: true,
          id: '11111111-1111-1111-1111-111111111111',
          name: 'pg_analytics',
        });
      }
      return jsonResponse({ detail: 'not found' }, 404);
    });

    renderConsole();
    const row = await screen.findByTestId('datasource-row-11111111-1111-1111-1111-111111111111');
    await user.click(within(row).getByRole('button', { name: /^Delete$/i }));

    const confirmDialog = screen.getByRole('dialog');
    expect(within(confirmDialog).getByText(/Delete this datasource\?/i)).toBeInTheDocument();
    await user.click(within(confirmDialog).getByRole('button', { name: /^Confirm$/i }));

    await waitFor(() => {
      expect(deletedCalled).toBe(true);
      expect(screen.getByText(/No datasources configured/i)).toBeInTheDocument();
    });
  });

  it('opens SchemaExplorerDrawer, renders PK & partition badges, filters tables, and triggers crawl', async () => {
    const user = userEvent.setup();
    const ds = makeDatasource();

    const initialSnapshots: StoredTableSnapshot[] = [
      {
        schema_name: 'public',
        table_name: 'fact_orders',
        table_comment: 'Order facts partitioned by created_at',
        columns_json: [
          { name: 'order_id', type: 'bigint', nullable: false, comment: 'Order ID', is_pk: true },
          { name: 'created_at', type: 'date', nullable: false, comment: 'Order date', is_pk: false },
          { name: 'amount', type: 'numeric(12,2)', nullable: true, comment: null, is_pk: false },
        ],
        partition_info: { type: 'RANGE', columns: ['created_at'] },
        crawled_at: '2026-12-17T02:00:00Z',
      },
      {
        schema_name: 'dwd',
        table_name: 'dim_customers',
        table_comment: 'Customer dimension',
        columns_json: [
          { name: 'customer_id', type: 'text', nullable: false, comment: null, is_pk: true },
          { name: 'region', type: 'text', nullable: false, comment: 'Region code', is_pk: false },
        ],
        partition_info: { type: 'HASH', columns: ['customer_id'] },
        crawled_at: '2026-12-17T02:00:00Z',
      },
    ];

    let snapshotsStore = initialSnapshots;
    let crawlPayloadCaptured: Record<string, unknown> | null = null;

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      const method = (init?.method ?? 'GET').toUpperCase();

      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse(makeCaller());
      }
      if (url.endsWith('/api/v1/admin/datasources') && method === 'GET') {
        return jsonResponse([ds]);
      }
      if (url.endsWith(`/api/v1/admin/datasources/${ds.id}/snapshots`) && method === 'GET') {
        return jsonResponse(snapshotsStore);
      }
      if (url.endsWith(`/api/v1/admin/datasources/${ds.id}/crawl`) && method === 'POST') {
        crawlPayloadCaptured = JSON.parse(String(init?.body)) as Record<string, unknown>;
        const newSnap: StoredTableSnapshot = {
          schema_name: 'dwd',
          table_name: 'dim_products',
          table_comment: 'Product catalog',
          columns_json: [
            { name: 'sku_id', type: 'text', nullable: false, comment: 'SKU', is_pk: true },
          ],
          partition_info: { type: 'LIST', columns: ['category'] },
          crawled_at: '2026-12-17T03:00:00Z',
        };
        snapshotsStore = [...initialSnapshots, newSnap];
        return jsonResponse({
          datasource_id: ds.id,
          tables_crawled: 3,
          snapshots: snapshotsStore,
        });
      }
      return jsonResponse({ detail: 'not found' }, 404);
    });

    renderConsole();
    const row = await screen.findByTestId(`datasource-row-${ds.id}`);
    await user.click(within(row).getByRole('button', { name: /Schema Explorer/i }));

    const drawer = await screen.findByRole('dialog');
    await within(drawer).findByText('public.fact_orders');

    // First table selected automatically: check PK + RANGE partition badge + columns
    expect(within(drawer).getByTestId('partition-strategy-badge')).toHaveTextContent('RANGE');
    expect(within(drawer).getByText('(created_at)')).toBeInTheDocument();
    expect(within(drawer).getByText('order_id')).toBeInTheDocument();
    expect(within(drawer).getByText('PK')).toBeInTheDocument();
    expect(within(drawer).getByText('numeric(12,2)')).toBeInTheDocument();

    // Quick link to Modeling Studio
    const studioLink = within(drawer).getByRole('link', { name: /Open in Modeling Studio/i });
    expect(studioLink).toHaveAttribute('href', `/models?datasource=${ds.id}`);

    // Filter tables by search input
    const searchInput = within(drawer).getByPlaceholderText(/Filter by schema or table name/i);
    await user.type(searchInput, 'dim_customers');

    expect(within(drawer).queryByText('fact_orders')).not.toBeInTheDocument();
    expect(within(drawer).getByText('dim_customers')).toBeInTheDocument();
    expect(within(drawer).getByTestId('partition-strategy-badge')).toHaveTextContent('HASH');
    expect(within(drawer).getByText('customer_id')).toBeInTheDocument();

    // Clear search and trigger crawl for "public, dwd"
    await user.clear(searchInput);
    const schemasInput = within(drawer).getByLabelText(/Schemas to Crawl/i);
    await user.clear(schemasInput);
    await user.type(schemasInput, 'public, dwd');
    await user.click(within(drawer).getByRole('button', { name: /Crawl Schemas/i }));

    await waitFor(() => {
      expect(crawlPayloadCaptured).toEqual({ schemas: ['public', 'dwd'] });
      expect(within(drawer).getByTestId('crawl-summary-banner')).toHaveTextContent('3 tables');
      expect(within(drawer).getByText('dim_products')).toBeInTheDocument();
    });

    // Click newly crawled table and verify LIST partition badge
    await user.click(within(drawer).getByText('dim_products'));
    expect(within(drawer).getByTestId('partition-strategy-badge')).toHaveTextContent('LIST');
    expect(within(drawer).getByText('(category)')).toBeInTheDocument();
  });
});
