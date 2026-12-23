import { expect, test, type Page, type Route } from '@playwright/test';

const SAMPLE_BUNDLE: Record<string, string> = {
  'domain.yaml': `version: "1.0"
domain: commerce
display_name: Commerce Analytics
datasource: pg_analytics
timezone: UTC
entities:
  - name: orders
    display_name: Orders
    physical_source:
      table: public.fact_orders
      partition:
        column: created_at
        dimension: created_at
        physical_format: date
    primary_key: order_id
    default_time_dimension: created_at
    dimensions:
      - name: order_id
        column: order_id
        type: string
      - name: region
        column: region
        type: string
      - name: created_at
        column: created_at
        type: date
    measures:
      - name: net_amount
        column: net_amount
        type: decimal
    relationships:
      - name: customer
        target_entity: customers
        cardinality: many_to_one
        join_on: orders.customer_id = customers.customer_id
metrics:
  - name: net_revenue
    type: atomic
    entity: orders
    expression: SUM(net_amount)
`,
  'entities/customers.yaml': `entities:
  - name: customers
    display_name: Customers
    physical_source:
      table: public.dim_customers
    primary_key: customer_id
    dimensions:
      - name: customer_id
        column: customer_id
        type: string
      - name: tier
        column: tier
        type: string
`,
};

const CALLER_ADMIN = {
  tenant_id: 'acme',
  user_id: 'e2e-admin',
  roles: ['admin'],
  org_scopes: [],
  allow_unbounded_partition_scan: false,
  can_view_compiled_sql: true,
  can_execute_exploratory_query: true,
  trace_id: 'trace-e2e-001',
  is_admin: true,
  is_platform_admin: false,
};

const DATASOURCE = {
  id: '11111111-1111-1111-1111-111111111111',
  name: 'pg_analytics',
  tenant_id: 'acme',
  dialect: 'postgresql',
  host: 'pg.internal',
  port: 5432,
  database_name: 'warehouse',
  username: 'ro_semantic',
  secret_kid: 'kid-1',
  ssl_mode: 'require',
  pool_config: {},
  max_limit_rows: 500,
  query_timeout_sec: 30,
  config_hash: 'hash-1',
  created_at: '2026-12-17T00:00:00Z',
  updated_at: '2026-12-17T01:00:00Z',
};

const DOMAIN_SUMMARY = {
  domain: 'commerce',
  display_name: 'Commerce Analytics',
  tenant_id: 'acme',
  datasource_id: DATASOURCE.id,
  datasource_name: DATASOURCE.name,
  published_version_id: 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
  version_num: 3,
  checksum_sha256: 'abc123def456abc123def456abc123def456abc123def456abc123def456abcd',
  allowed_tenants: [],
  updated_at: '2026-12-17T02:00:00Z',
};

const AUDIT_ENTRY = {
  query_id: 'q-e2e-001',
  trace_id: 'trace-e2e-audit-001',
  tenant_id: 'acme',
  user_id: 'e2e-admin',
  tool_name: 'execute_semantic_query',
  domain_name: 'commerce',
  datasource_name: 'pg_analytics',
  request_dsl: {
    domain: 'commerce',
    metrics: ['net_revenue'],
    dimensions: ['orders.region'],
    filters: [{ field: 'orders.region', operator: 'eq', value: 'EAST' }],
    limit: 500,
  },
  compiled_sql: "SELECT region AS \"orders.region\", SUM(net_amount) AS net_revenue FROM public.fact_orders WHERE region = 'EAST' GROUP BY 1",
  status: 'success',
  error_code: null,
  db_error_code: null,
  compile_ms: 11,
  exec_ms: 42,
  row_count: 1,
  is_truncated: false,
  created_at: '2026-12-17T03:00:00Z',
};

function fulfillJson(route: Route, body: unknown, status = 200) {
  return route.fulfill({
    status,
    contentType: 'application/json',
    headers: {
      'X-Trace-Id': 'trace-e2e-001',
    },
    body: JSON.stringify(body),
  });
}

async function installApiMocks(page: Page) {
  await page.route('**/healthz', (route) => fulfillJson(route, { status: 'ok' }));
  await page.route('**/readyz', (route) =>
    fulfillJson(route, { status: 'ready', meta_db: true, ir_cache: true }),
  );

  await page.route('**/api/**', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const pathname = url.pathname;
    const method = request.method().toUpperCase();

    if (pathname === '/api/v1/auth/login' && method === 'POST') {
      const payload = request.postDataJSON() as { username?: string; password?: string } | null;
      if (payload?.username === 'admin' && payload?.password === 'local-console-change-2026') {
        return fulfillJson(route, {
          access_token: 'e2e-admin-jwt',
          token_type: 'bearer',
          expires_in: 28800,
          caller: CALLER_ADMIN,
        });
      }
      return fulfillJson(
        route,
        { detail: { error_code: 'INVALID_CREDENTIALS', message: 'Invalid username or password' } },
        401,
      );
    }

    if (pathname === '/api/v1/auth/me') {
      const authHeader = request.headers()['authorization'];
      if (authHeader === 'Bearer e2e-admin-jwt') {
        return fulfillJson(route, CALLER_ADMIN);
      }
      return fulfillJson(route, { detail: 'Missing bearer token' }, 401);
    }

    if (pathname === '/api/v1/admin/datasources' && method === 'GET') {
      return fulfillJson(route, [DATASOURCE]);
    }

    if (pathname === `/api/v1/admin/datasources/${DATASOURCE.id}/test` && method === 'POST') {
      return fulfillJson(route, {
        ok: true,
        read_only: true,
        latency_ms: 8.4,
        grants: ['SELECT'],
        error: null,
      });
    }

    if (pathname === '/api/v1/admin/models' && method === 'GET') {
      return fulfillJson(route, [DOMAIN_SUMMARY]);
    }

    if (pathname === '/api/v1/admin/models/commerce/export' && method === 'GET') {
      return fulfillJson(route, {
        domain: 'commerce',
        version_num: 3,
        checksum_sha256: DOMAIN_SUMMARY.checksum_sha256,
        tenant_id: 'acme',
        files: SAMPLE_BUNDLE,
      });
    }

    if (pathname === '/api/v1/admin/models/commerce/validate' && method === 'POST') {
      return fulfillJson(route, {
        valid: true,
        error_count: 0,
        warning_count: 0,
        issues: [],
      });
    }

    if (pathname === '/api/v1/agent/tools/search_semantic_assets' && method === 'POST') {
      return fulfillJson(route, {
        entities: [
          {
            domain: 'commerce',
            name: 'orders',
            display_name: 'Orders',
            summary: 'Fact table for completed e-commerce orders',
            caveats: ['Excludes cancelled orders'],
            dimensions: ['region', 'created_at'],
            score: 0.0328,
          },
        ],
        metrics: [
          {
            domain: 'commerce',
            name: 'net_revenue',
            display_name: 'Net Revenue',
            entity: 'orders',
            type: 'atomic',
            description: 'Sum of net order amount',
            unit: 'USD',
            synonyms: ['net sales'],
            score: 0.0315,
          },
        ],
        glossary: [],
        verified_queries: [],
        search_mode: 'hybrid',
        degraded: false,
      });
    }

    if (pathname === '/api/v1/agent/tools/get_model_details' && method === 'POST') {
      return fulfillJson(route, {
        domains: [
          {
            domain: 'commerce',
            display_name: 'Commerce Analytics',
            datasource: 'pg_analytics',
            timezone: 'UTC',
            entities: ['orders'],
            metrics: ['net_revenue'],
          },
        ],
        entities: [
          {
            domain: 'commerce',
            name: 'orders',
            display_name: 'Orders',
            description: 'Completed orders',
            primary_key: 'order_id',
            default_time_dimension: 'created_at',
            partition: {
              required: true,
              column: 'created_at',
              dimension: 'created_at',
              max_range_days: 90,
              time_unit: 'day',
            },
            caveats: ['Excludes cancelled orders'],
            dimensions: [
              {
                name: 'region',
                type: 'string',
                description: 'Sales region',
                granularity: [],
                allow_live_lookup: true,
                enum_preview: [{ value: 'EAST', aliases: ['East China', '华东'] }],
                enum_truncated: false,
              },
            ],
            relationships: [
              {
                edge_name: 'orders_to_customers',
                source_entity: 'orders',
                target_entity: 'customers',
                cardinality: 'many_to_one',
                join_type: 'left',
                role_prefix: 'customer',
                description: null,
              },
            ],
          },
        ],
        metrics: [
          {
            domain: 'commerce',
            name: 'net_revenue',
            display_name: 'Net Revenue',
            type: 'atomic',
            entity: 'orders',
            expression: 'SUM(net_amount)',
            base_metric: null,
            base_expression: null,
            filters: [],
            non_additive: false,
            unit: 'USD',
            description: 'Total net revenue',
          },
        ],
        exploratory: {
          domains: [
            {
              domain: 'commerce',
              limits: {},
              entities: [
                {
                  name: 'orders',
                  available: true,
                  dimensions: [{ name: 'region', type: 'string', functions: ['count_non_null', 'count_distinct'] }],
                  measures: [{ name: 'net_amount', type: 'decimal', functions: ['sum', 'avg', 'min', 'max', 'count_non_null', 'count_distinct'] }],
                },
              ],
            },
          ],
        },
      });
    }

    if (pathname === '/api/v1/agent/tools/lookup_dimension_values' && method === 'POST') {
      return fulfillJson(route, {
        entity: 'orders',
        dimension: 'region',
        matches: [
          {
            value: 'EAST',
            aliases: ['East China', '华东'],
            confidence: 0.96,
            source: 'dictionary',
          },
        ],
      });
    }

    if (pathname === '/api/v1/agent/tools/execute_exploratory_query' && method === 'POST') {
      const payload = request.postDataJSON() as { dry_run?: boolean };
      return fulfillJson(route, {
        query_id: 'explore-e2e-001',
        trace_id: 'trace-e2e-exploratory-001',
        query_type: 'exploratory',
        governance_status: 'unverified',
        warning: 'Exploratory results are unverified.',
        dry_run: Boolean(payload.dry_run),
        normalized_query: {
          domain: 'commerce', root_entity: 'orders', dimensions: ['orders.region'],
          aggregations: [{ function: 'sum', field: 'orders.net_amount', alias: 'total', filters: [] }],
          filters: [], having: [], order_by: [], limit: 10,
        },
        columns: [{ name: 'region', type: 'string', role: 'dimension' }, { name: 'total', type: 'decimal', role: 'aggregation' }],
        rows: payload.dry_run ? [] : [{ region: 'EAST', total: 128500.5 }],
        row_count: payload.dry_run ? 0 : 1,
        is_truncated: false,
        truncation_reason: null,
        execution_time_ms: 17,
        lineage_summary: {
          datasource: 'pg_analytics', root_entity: 'orders', join_paths: [],
          applied_filters: ["orders.is_test = false"], mandatory_filter_policies: ['exclude_test_orders'],
          caveats: [], compiled_sql: 'SELECT region, SUM(net_amount) AS total FROM public.fact_orders GROUP BY 1',
        },
      });
    }

    if (pathname === '/api/v1/agent/tools/execute_semantic_query' && method === 'POST') {
      return fulfillJson(route, {
        query_id: 'q-e2e-001',
        trace_id: 'trace-e2e-exec-001',
        dry_run: false,
        columns: [
          { name: 'orders.region', type: 'string', role: 'dimension', non_additive: false },
          { name: 'net_revenue', type: 'decimal', role: 'metric', non_additive: false },
        ],
        rows: [{ 'orders.region': 'EAST', net_revenue: 128500.5 }],
        row_count: 1,
        is_truncated: false,
        truncation_reason: null,
        execution_time_ms: 42,
        lineage_summary: {
          datasource: 'pg_analytics',
          applied_filters: ["orders.region = 'EAST'", "RLS: tenant_id = 'acme'"],
          metric_definitions: { net_revenue: 'SUM(net_amount)' },
          compiled_sql: AUDIT_ENTRY.compiled_sql,
        },
      });
    }

    if (pathname === '/api/v1/admin/audit/queries' && method === 'GET') {
      return fulfillJson(route, {
        items: [AUDIT_ENTRY],
        total: 1,
        limit: Number(url.searchParams.get('limit') ?? 20),
        offset: Number(url.searchParams.get('offset') ?? 0),
      });
    }

    return fulfillJson(route, { detail: `Unhandled mock route: ${method} ${pathname}` }, 404);
  });
}

test('full console smoke flow: Login -> Overview -> DataSources -> Models -> Playground -> Audit & i18n toggle', async ({
  page,
}) => {
  const consoleErrors: string[] = [];
  const pageErrors: string[] = [];

  page.on('console', (msg) => {
    if (msg.type() === 'error') {
      consoleErrors.push(msg.text());
    }
  });
  page.on('pageerror', (err) => {
    pageErrors.push(err.message);
  });

  await installApiMocks(page);

  // 1. Login Page (default zh-CN, username/password primary tab)
  await page.goto('/');
  await expect(page.getByRole('heading', { name: '语义层控制台登录' })).toBeVisible();

  await page.locator('#username-input').fill('admin');
  await page.locator('#password-input').fill('local-console-change-2026');
  await page.locator('button[type="submit"]').click();

  // 2. Overview Page: health probes + counters
  await expect(page.getByTestId('healthz-status')).toContainText('ok');
  await expect(page.getByTestId('readyz-status')).toContainText('ready');
  await expect(page.getByTestId('metric-datasources-count')).toHaveText('1');
  await expect(page.getByTestId('metric-domains-count')).toHaveText('1');
  await expect(page.getByTestId('metric-audit-count')).toHaveText('1');

  // Toggle zh-CN -> en-US -> zh-CN
  await page.getByRole('button', { name: /切换语言|Switch language/i }).click();
  await expect(page.locator('html')).toHaveAttribute('lang', 'en-US');
  await expect(page.getByRole('heading', { name: 'Overview & Telemetry' })).toBeVisible();

  await page.getByRole('button', { name: /切换语言|Switch language/i }).click();
  await expect(page.locator('html')).toHaveAttribute('lang', 'zh-CN');
  await expect(page.getByRole('heading', { name: '系统总览与控制平面' })).toBeVisible();

  // 3. DataSources Page
  await page.locator('nav a[href="/datasources"]').click();
  const dsRow = page.getByTestId(`datasource-row-${DATASOURCE.id}`);
  await expect(dsRow).toBeVisible();
  await expect(dsRow).toContainText('pg_analytics');

  await dsRow.getByRole('button', { name: '测试连接' }).click();
  await expect(page.getByTestId(`test-success-${DATASOURCE.id}`)).toContainText('READ-ONLY');

  // 4. Modeling Studio Page: graph nodes + FR-203 validation
  await page.locator('nav a[href="/models"]').click();
  await expect(page.getByTestId('graph-entity-node-orders')).toBeVisible();
  await expect(page.getByTestId('graph-entity-node-customers')).toBeVisible();

  await page.getByRole('button', { name: /校验 \(FR-203\)/i }).click();
  await expect(page.getByTestId('validation-status-badge')).toContainText('校验通过');

  // 5. Agent Playground Page: 4-step search -> details -> lookup -> execute
  await page.locator('nav a[href="/playground"]').click();
  await page.getByTestId('search-query-input').fill('net revenue');
  await page.getByTestId('search-submit-btn').click();

  const entityHit = page.getByTestId('search-hit-entity-orders');
  await expect(entityHit).toBeVisible();
  await entityHit.click();

  const metricCard = page.getByTestId('detail-metric-net_revenue');
  await expect(metricCard).toBeVisible();
  await metricCard.getByRole('button', { name: /\+ 指标/i }).click();
  await expect(page.getByTestId('dsl-metric-chip-net_revenue')).toBeVisible();

  await page.getByTestId('lookup-dim-orders-region').click();
  await expect(page.getByTestId('enum-match-list')).toContainText('EAST');
  await page.getByTestId('use-filter-EAST').click();

  await page.getByTestId('dsl-execute-btn').click();
  await expect(page.getByTestId('query-result-panel')).toContainText('128500.5');
  await expect(page.getByTestId('compiled-sql-viewer')).toContainText('SELECT region');

  // 6. Exploratory flow: authorized discovery -> dry run -> unverified execution.
  await page.getByTestId('playground-mode-exploratory').click();
  await page.getByTestId('exploratory-mode-json').click();
  await page.getByTestId('exploratory-json-input').fill(JSON.stringify({
    domain: 'commerce',
    root_entity: 'orders',
    purpose: { user_question: 'Revenue by region?', reason: 'No governed metric fits', considered_metrics: ['net_revenue'] },
    aggregations: [{ function: 'sum', field: 'orders.net_amount', alias: 'total', filters: [] }],
    dimensions: ['orders.region'], filters: [], having: [], join_hints: {}, order_by: [], limit: 10,
  }));
  await page.getByTestId('exploratory-dry-run-btn').click();
  await expect(page.getByTestId('unverified-governance-banner')).toContainText('UNVERIFIED');
  await expect(page.getByTestId('exploratory-result-panel')).toContainText('0 行');
  await page.getByTestId('exploratory-execute-btn').click();
  await expect(page.getByTestId('exploratory-result-panel')).toContainText('128500.5');
  await expect(page.getByTestId('exploratory-mandatory-policies')).toContainText('exclude_test_orders');

  // 7. Audit Logs Page: row + detail drawer
  await page.locator('nav a[href="/audit"]').click();
  const auditRow = page.getByTestId('audit-row-q-e2e-001');
  await expect(auditRow).toBeVisible();
  await auditRow.click();

  const drawer = page.getByTestId('audit-detail-drawer');
  await expect(drawer).toBeVisible();
  await expect(drawer.getByTestId('audit-drawer-request-dsl')).toContainText('net_revenue');

  // Zero uncaught console or page errors across the entire journey
  expect(consoleErrors).toEqual([]);
  expect(pageErrors).toEqual([]);
});
