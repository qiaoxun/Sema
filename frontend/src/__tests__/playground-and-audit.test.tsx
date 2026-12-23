import { EditorView } from '@codemirror/view';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useState } from 'react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import { DslBuilderPanel } from '../components/playground/DslBuilderPanel';
import { ExploratoryDslBuilderPanel } from '../components/playground/ExploratoryDslBuilderPanel';
import type { ExploratoryQueryDSL, SemanticQueryDSL } from '../lib/agentApi';
import type {
  AuditLogEntry,
  AuditQueryPage,
  CallerIdentity,
  ExecuteExploratoryQueryResponse,
  ExecuteSemanticQueryResponse,
  GetModelDetailsResponse,
  LookupDimensionValuesResponse,
  SearchAssetsResponse,
} from '../lib/api';
import { AuthProvider } from '../lib/auth';
import { I18nProvider } from '../lib/i18n';
import { ThemeProvider } from '../lib/theme';

function renderApp(initialEntries: string[]) {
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

function jsonResponse(
  body: unknown,
  status = 200,
  headers: Record<string, string> = {},
) {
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
    user_id: 'alice-analyst',
    roles: ['analyst'],
    org_scopes: ['east'],
    allow_unbounded_partition_scan: false,
    can_view_compiled_sql: true,
    trace_id: 'trace-playground-1',
    is_admin: false,
    is_platform_admin: false,
    ...overrides,
  };
}

function makeAuditEntry(overrides: Partial<AuditLogEntry> = {}): AuditLogEntry {
  return {
    query_id: 'q-001',
    trace_id: 'trace-audit-001',
    tenant_id: 'acme',
    user_id: 'analyst-1',
    tool_name: 'execute_semantic_query',
    domain_name: 'commerce',
    datasource_name: 'pg_analytics',
    request_dsl: {
      domain: 'commerce',
      metrics: ['net_revenue'],
      dimensions: ['orders.region'],
      limit: 500,
    },
    compiled_sql: 'SELECT region, SUM(net_amount) AS net_revenue FROM fact_orders GROUP BY 1',
    status: 'success',
    error_code: null,
    db_error_code: null,
    compile_ms: 14,
    exec_ms: 68,
    row_count: 12,
    is_truncated: false,
    created_at: '2026-12-17T03:00:00Z',
    ...overrides,
  };
}

describe('Agent Playground & Query Audit Console', () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem('sl_locale', 'en-US');
    sessionStorage.setItem('sl_bearer_token', 'test-jwt');
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('executes full 4-step Agent Sandbox flow from Search -> Details -> Lookup -> Execute', async () => {
    const user = userEvent.setup();
    let capturedExecuteDsl: Record<string, unknown> | null = null;

    const searchPayload: SearchAssetsResponse = {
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
      glossary: [
        {
          domain: 'commerce',
          term: 'GMV',
          synonyms: ['Gross Merchandise Value'],
          definition: 'Gross order value before discounts',
          mapped_metrics: ['net_revenue'],
          score: 0.021,
        },
      ],
      verified_queries: [
        {
          domain: 'commerce',
          id: 'vq-1',
          question: 'Net revenue by region',
          metrics: ['net_revenue'],
          dimensions: ['orders.region'],
          dsl: { domain: 'commerce', metrics: ['net_revenue'], dimensions: ['orders.region'] },
          score: 0.029,
        },
      ],
      search_mode: 'hybrid',
      degraded: false,
    };

    const detailsPayload: GetModelDetailsResponse = {
      domains: [
        {
          domain: 'commerce',
          display_name: 'Commerce',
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
              enum_preview: [{ value: 'EAST', aliases: ['East China'] }],
              enum_truncated: false,
            },
            {
              name: 'created_at',
              type: 'date',
              description: 'Order date',
              granularity: ['day', 'month'],
              allow_live_lookup: false,
              enum_preview: [],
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
    };

    const lookupPayload: LookupDimensionValuesResponse = {
      entity: 'orders',
      dimension: 'region',
      matches: [
        {
          value: 'EAST',
          aliases: ['East China', '华东'],
          confidence: 0.96,
          source: 'dictionary',
        },
        {
          value: 'WEST',
          aliases: ['West China'],
          confidence: 0.72,
          source: 'live',
        },
      ],
    };

    const executePayload: ExecuteSemanticQueryResponse = {
      query_id: 'q-sandbox-999',
      trace_id: 'trace-exec-999',
      dry_run: false,
      columns: [
        { name: 'orders.region', type: 'string', role: 'dimension', non_additive: false },
        { name: 'net_revenue', type: 'decimal', role: 'metric', non_additive: false },
      ],
      rows: [{ 'orders.region': 'EAST', net_revenue: 128500.5 }],
      row_count: 1,
      is_truncated: true,
      truncation_reason: 'Row cap of 500 reached',
      execution_time_ms: 42,
      lineage_summary: {
        datasource: 'pg_analytics',
        applied_filters: [
          "orders.region = 'EAST'",
          "RLS: tenant_id = 'acme'",
        ],
        metric_definitions: {
          net_revenue: 'SUM(orders.net_amount)',
        },
        compiled_sql:
          "SELECT region AS \"orders.region\", SUM(net_amount) AS net_revenue FROM public.fact_orders WHERE region = 'EAST' GROUP BY 1",
      },
    };

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url =
        typeof input === 'string'
          ? input
          : input instanceof Request
            ? input.url
            : String(input);
      if (url.endsWith('/api/v1/auth/me')) {
        // Non-admin analyst should still be able to access /playground
        return jsonResponse(makeCaller({ is_admin: false, can_view_compiled_sql: true }));
      }
      if (url.endsWith('/api/v1/agent/tools/search_semantic_assets')) {
        return jsonResponse(searchPayload);
      }
      if (url.endsWith('/api/v1/agent/tools/get_model_details')) {
        return jsonResponse(detailsPayload);
      }
      if (url.endsWith('/api/v1/agent/tools/lookup_dimension_values')) {
        return jsonResponse(lookupPayload);
      }
      if (url.endsWith('/api/v1/agent/tools/execute_semantic_query')) {
        capturedExecuteDsl = JSON.parse(String(init?.body)) as Record<string, unknown>;
        return jsonResponse(executePayload);
      }
      return jsonResponse({ detail: 'not found' }, 404);
    });

    renderApp(['/playground']);

    // Step 1: Search
    const searchInput = await screen.findByTestId('search-query-input');
    await user.type(searchInput, 'net revenue');
    await user.click(screen.getByTestId('search-submit-btn'));

    const entityHit = await screen.findByTestId('search-hit-entity-orders');
    expect(entityHit).toHaveTextContent('commerce.orders');
    expect(entityHit).toHaveTextContent('0.0328');
    expect(screen.getByTestId('search-hit-metric-net_revenue')).toBeInTheDocument();

    // Clicking entity hit fetches Step 2 get_model_details
    await user.click(entityHit);

    const entityDetail = await screen.findByTestId('detail-entity-orders');
    expect(entityDetail).toHaveTextContent('order_id');
    expect(entityDetail).toHaveTextContent('orders → customers (many_to_one');
    expect(screen.getByTestId('caveats-orders')).toHaveTextContent('Excludes cancelled orders');
    expect(screen.getByTestId('detail-metric-net_revenue')).toHaveTextContent('SUM(net_amount)');

    // Click "+ Metric" on net_revenue & "+ Dim" on region
    const metricCard = screen.getByTestId('detail-metric-net_revenue');
    await user.click(within(metricCard).getByRole('button', { name: /\+ Metric/i }));
    expect(screen.getByTestId('dsl-metric-chip-net_revenue')).toBeInTheDocument();

    // Step 3: Click "Lookup Values" on orders.region
    await user.click(screen.getByTestId('lookup-dim-orders-region'));

    const matchList = await screen.findByTestId('enum-match-list');
    expect(matchList).toHaveTextContent('EAST');
    expect(matchList).toHaveTextContent('dictionary');
    expect(matchList).toHaveTextContent('96%');
    expect(matchList).toHaveTextContent('East China');

    // Clicking "Use as Filter" appends {field: 'orders.region', operator: 'eq', value: 'EAST'}
    await user.click(screen.getByTestId('use-filter-EAST'));
    const filterRow0 = await screen.findByTestId('dsl-filter-row-0');
    expect(within(filterRow0).getByLabelText('Filter 1 field')).toHaveValue('orders.region');
    expect(within(filterRow0).getByLabelText('Filter 1 value')).toHaveValue('EAST');

    // Step 4: Execute query
    await user.click(screen.getByTestId('dsl-execute-btn'));

    const resultPanel = await screen.findByTestId('query-result-panel');
    expect(resultPanel).toHaveTextContent('q-sandbox-999');
    expect(resultPanel).toHaveTextContent('42ms');
    expect(resultPanel).toHaveTextContent('128500.5');

    // Truncation banner, applied_filters, metric_definitions & compiled SQL
    expect(screen.getByTestId('truncation-warning-banner')).toHaveTextContent(
      'Row cap of 500 reached',
    );
    expect(resultPanel).toHaveTextContent("RLS: tenant_id = 'acme'");
    expect(resultPanel).toHaveTextContent('SUM(orders.net_amount)');

    const sqlViewer = await screen.findByTestId('compiled-sql-viewer');
    expect(sqlViewer.textContent).toContain('SELECT region');

    expect(capturedExecuteDsl).toMatchObject({
      domain: 'commerce',
      metrics: ['net_revenue'],
      filters: [{ field: 'orders.region', operator: 'eq', value: 'EAST' }],
      dry_run: false,
    });
  });

  it('renders SelfHealingError card with suggested_fix and redacts SQL when can_view_compiled_sql is false', async () => {
    const user = userEvent.setup();
    let callCount = 0;

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url =
        typeof input === 'string'
          ? input
          : input instanceof Request
            ? input.url
            : String(input);
      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse(
          makeCaller({ is_admin: false, can_view_compiled_sql: false }),
        );
      }
      if (url.endsWith('/api/v1/agent/tools/execute_semantic_query')) {
        callCount += 1;
        if (callCount === 1) {
          return jsonResponse(
            {
              error_code: 'AMBIGUOUS_JOIN_PATH',
              http_status: 422,
              retryable_by_agent: true,
              message: "Multiple join paths exist between 'orders' and 'users'.",
              details: { candidate_roles: ['buyer', 'seller'] },
              suggested_fix: "Specify join_hints or use role prefix 'buyer.country'.",
              trace_id: 'trace-err-422',
            },
            422,
          );
        }
        return jsonResponse({
          query_id: 'q-redacted-1',
          trace_id: 'trace-redacted-1',
          dry_run: true,
          columns: [
            { name: 'net_revenue', type: 'decimal', role: 'metric', non_additive: false },
          ],
          rows: [],
          row_count: 0,
          is_truncated: false,
          truncation_reason: null,
          execution_time_ms: 9,
          lineage_summary: {
            datasource: 'pg_analytics',
            applied_filters: ["RLS: tenant_id = 'acme'"],
            metric_definitions: { net_revenue: 'SUM(net_amount)' },
            compiled_sql: '[redacted]',
          },
        } satisfies ExecuteSemanticQueryResponse);
      }
      return jsonResponse({ detail: 'not found' }, 404);
    });

    renderApp(['/playground']);

    // Add a metric directly in Step 4 and trigger execution -> 422 SelfHealingError
    const metricInput = await screen.findByLabelText(/Metrics \(metrics\[\]\)/i);
    await user.type(metricInput, 'net_revenue{enter}');
    await user.click(screen.getByTestId('dsl-execute-btn'));

    const errCard = await screen.findByTestId('self-healing-error-card');
    expect(errCard).toHaveTextContent('AMBIGUOUS_JOIN_PATH');
    expect(errCard).toHaveTextContent('HTTP 422');
    expect(errCard).toHaveTextContent('Retryable by Agent');
    expect(errCard).toHaveTextContent('trace-err-422');
    expect(errCard).toHaveTextContent(
      "Specify join_hints or use role prefix 'buyer.country'.",
    );

    // Dry Run succeeds with redacted SQL -> lock banner displayed, no SQL viewer
    await user.click(screen.getByTestId('dsl-dry-run-btn'));

    const redactedBanner = await screen.findByTestId('compiled-sql-redacted-banner');
    expect(redactedBanner).toHaveTextContent('Compiled SQL Redacted by Caller Role');
    expect(screen.queryByTestId('compiled-sql-viewer')).not.toBeInTheDocument();
  });

  it('switches DslBuilderPanel to JSON mode and preserves valid DSL edits', async () => {
    const user = userEvent.setup();
    const onExecuteSpy = vi.fn();

    function ControlledWrapper() {
      const [dsl, setDsl] = useState<SemanticQueryDSL>({
        domain: 'commerce',
        metrics: ['net_revenue'],
        dimensions: ['orders.region'],
        filters: [],
        limit: 100,
        dry_run: false,
      });
      return (
        <QueryClientProvider client={new QueryClient()}>
          <ThemeProvider>
            <I18nProvider>
              <DslBuilderPanel
                dsl={dsl}
                onChange={setDsl}
                onExecute={onExecuteSpy}
                isExecuting={false}
              />
            </I18nProvider>
          </ThemeProvider>
        </QueryClientProvider>
      );
    }

    render(<ControlledWrapper />);

    // Switch to JSON mode
    await user.click(screen.getByTestId('dsl-mode-json'));
    const jsonWrap = await screen.findByTestId('dsl-json-editor-wrap');
    expect(jsonWrap.textContent).toContain('"net_revenue"');

    // Update CodeMirror document cleanly via EditorView.findFromDOM
    const cmContent = jsonWrap.querySelector('.cm-content') as HTMLElement | null;
    expect(cmContent).not.toBeNull();
    const view = EditorView.findFromDOM(cmContent as HTMLElement);
    expect(view).not.toBeNull();

    const updatedDslJson = JSON.stringify(
      {
        domain: 'commerce',
        metrics: ['net_revenue', 'order_count'],
        dimensions: ['orders.region'],
        filters: [{ field: 'orders.status', operator: 'eq', value: 'paid' }],
        limit: 250,
        dry_run: false,
      },
      null,
      2,
    );

    view?.dispatch({
      changes: {
        from: 0,
        to: view.state.doc.length,
        insert: updatedDslJson,
      },
    });

    // Switch back to Visual mode and confirm parsed edits persisted
    await user.click(screen.getByTestId('dsl-mode-visual'));
    expect(await screen.findByTestId('dsl-metric-chip-order_count')).toBeInTheDocument();
    expect(screen.getByTestId('dsl-filter-row-0')).toBeInTheDocument();
    expect(screen.getByLabelText(/Limit/i)).toHaveValue(250);

    // Execute and verify propagated DSL
    await user.click(screen.getByTestId('dsl-execute-btn'));
    expect(onExecuteSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        domain: 'commerce',
        metrics: ['net_revenue', 'order_count'],
        limit: 250,
        filters: [{ field: 'orders.status', operator: 'eq', value: 'paid' }],
      }),
      false,
    );
  });

  it('executes metadata-backed exploratory dry runs, preserves governed state, and protects returned SQL', async () => {
    const user = userEvent.setup();
    let exploratoryPayload: Record<string, unknown> | null = null;
    const detailsPayload: GetModelDetailsResponse = {
      domains: [], entities: [], metrics: [],
      exploratory: {
        domains: [{
          domain: 'commerce', limits: {}, entities: [{
            name: 'orders', available: true,
            dimensions: [{ name: 'region', type: 'string', functions: ['count_distinct'] }],
            measures: [{ name: 'amount', type: 'decimal', functions: ['sum'] }],
          }],
        }],
      },
    };
    const exploratoryResponse: ExecuteExploratoryQueryResponse = {
      query_id: 'explore-1', trace_id: 'trace-explore-1', query_type: 'exploratory',
      governance_status: 'unverified', warning: 'This result is not a governed metric.', dry_run: true,
      normalized_query: {
        root_entity: 'orders', aggregations: [{ function: 'count_rows', alias: 'row_count' }],
        dimensions: [], time_dimension: null, filters: [], having: [], order_by: [],
      },
      columns: [], rows: [], row_count: 0, is_truncated: false, truncation_reason: null,
      execution_time_ms: 7,
      lineage_summary: {
        datasource: 'analytics', root_entity: 'orders', join_paths: ['orders -> customers'],
        mandatory_filter_policies: ['tenant_id = caller.tenant_id'], applied_filters: ['tenant_id = acme'],
        caveats: ['Exploratory query'], compiled_sql: 'SELECT COUNT(*) FROM orders',
      },
    };

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      if (url.endsWith('/api/v1/auth/me')) return jsonResponse(makeCaller({ can_view_compiled_sql: false }));
      if (url.endsWith('/api/v1/agent/tools/get_model_details')) return jsonResponse(detailsPayload);
      if (url.endsWith('/api/v1/agent/tools/execute_exploratory_query')) {
        exploratoryPayload = JSON.parse(String(init?.body)) as Record<string, unknown>;
        return jsonResponse(exploratoryPayload?.dry_run ? exploratoryResponse : {
          ...exploratoryResponse, dry_run: false,
          columns: [{ name: 'row_count', role: 'aggregation', type: 'integer' }],
          rows: [{ row_count: 42 }], row_count: 1,
        });
      }
      return jsonResponse({ detail: 'not found' }, 404);
    });

    renderApp(['/playground']);
    const governedMetricInput = await screen.findByLabelText(/Metrics \(metrics\[\]\)/i);
    await user.type(governedMetricInput, 'net_revenue{enter}');
    expect(screen.getByTestId('dsl-metric-chip-net_revenue')).toBeInTheDocument();

    await user.click(screen.getByTestId('fetch-details-btn'));
    await user.click(screen.getByTestId('playground-mode-exploratory'));
    const rootEntity = await screen.findByTestId('exploratory-root-entity');
    await user.selectOptions(screen.getByLabelText('Domain'), 'commerce');
    await user.selectOptions(rootEntity, 'orders');
    await user.click(screen.getByTestId('exploratory-dry-run-btn'));

    await screen.findByTestId('exploratory-result-panel');
    expect(exploratoryPayload).toMatchObject({ domain: 'commerce', root_entity: 'orders', dry_run: true });
    expect(screen.getByTestId('unverified-governance-banner')).toHaveTextContent('UNVERIFIED');
    expect(screen.getByTestId('exploratory-normalized-plan')).toHaveTextContent('orders');
    expect(screen.getByTestId('exploratory-joins')).toHaveTextContent('orders -> customers');
    expect(screen.getByTestId('exploratory-mandatory-policies')).toHaveTextContent('tenant_id = caller.tenant_id');
    expect(screen.getByTestId('exploratory-caveats')).toHaveTextContent('Exploratory query');
    expect(screen.getByTestId('exploratory-sql-not-returned')).toBeInTheDocument();
    expect(screen.queryByTestId('exploratory-compiled-sql')).not.toBeInTheDocument();

    await user.click(screen.getByTestId('exploratory-execute-btn'));
    const table = await within(screen.getByTestId('exploratory-result-panel')).findByRole('table');
    expect(within(table).getByRole('columnheader', { name: /row_count/ })).toBeVisible();
    expect(within(table).getByRole('cell', { name: '42' })).toBeVisible();
    expect(screen.getByTestId('unverified-governance-banner')).toBeVisible();

    // Selecting a measure in Visual mode must emit a qualified entity.field name.
    const agg0 = screen.getByTestId('exploratory-aggregate-0');
    await user.selectOptions(within(agg0).getByLabelText('Field'), 'orders.amount');
    await user.click(screen.getByTestId('exploratory-dry-run-btn'));
    await waitFor(() => {
      expect(exploratoryPayload).toMatchObject({
        aggregations: [
          expect.objectContaining({ field: 'orders.amount', function: 'sum' }),
        ],
      });
    });

    await user.click(screen.getByTestId('playground-mode-governed'));
    expect(await screen.findByTestId('dsl-metric-chip-net_revenue')).toBeInTheDocument();
  });

  it('renders AuditLogsPage with filters, pagination, detail drawer, SQL masking, and platform-admin tenant filter', async () => {
    const user = userEvent.setup();
    const requestedUrls: string[] = [];

    const entry1 = makeAuditEntry({
      query_id: 'q-001',
      status: 'blocked',
      error_code: 'MISSING_PARTITION_FILTER',
      compiled_sql: null,
    });
    const entry2 = makeAuditEntry({
      query_id: 'q-002',
      status: 'success',
      user_id: 'analyst-2',
    });

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url =
        typeof input === 'string'
          ? input
          : input instanceof Request
            ? input.url
            : String(input);
      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse(
          makeCaller({
            is_admin: true,
            is_platform_admin: false,
            can_view_compiled_sql: true,
          }),
        );
      }
      if (url.includes('/api/v1/admin/audit/queries')) {
        requestedUrls.push(url);
        const parsed = new URL(url, 'http://localhost');
        const offset = Number(parsed.searchParams.get('offset') ?? '0');
        const page: AuditQueryPage =
          offset >= 20
            ? { items: [entry2], total: 21, limit: 20, offset: 20 }
            : { items: [entry1, entry2], total: 21, limit: 20, offset: 0 };
        return jsonResponse(page);
      }
      return jsonResponse({ detail: 'not found' }, 404);
    });

    const firstRender = renderApp(['/audit']);

    // Tenant admin should NOT see tenant_id filter input
    await screen.findByTestId('audit-row-q-001');
    expect(screen.queryByLabelText(/Tenant ID/i)).not.toBeInTheDocument();

    // Apply status & user_id filters
    await user.selectOptions(screen.getByLabelText(/Status/i), 'blocked');
    await user.type(screen.getByLabelText(/User ID/i), 'analyst-1');
    await user.click(screen.getByTestId('audit-apply-filters'));

    await waitFor(() => {
      expect(
        requestedUrls.some(
          (u) => u.includes('status=blocked') && u.includes('user_id=analyst-1'),
        ),
      ).toBe(true);
    });

    // Pagination Next / Prev
    expect(screen.getByTestId('audit-pagination-summary')).toHaveTextContent(
      'Showing 1–2 / 21 records',
    );
    await user.click(screen.getByTestId('audit-next-page'));
    await waitFor(() => {
      expect(requestedUrls.some((u) => u.includes('offset=20'))).toBe(true);
    });
    await user.click(screen.getByTestId('audit-prev-page'));
    await waitFor(() => {
      expect(requestedUrls.filter((u) => u.includes('offset=0')).length).toBeGreaterThan(
        1,
      );
    });

    // Click row q-002 to open detail slide-over drawer with request_dsl and compiled_sql
    await user.click(await screen.findByTestId('audit-row-q-002'));
    const drawer = await screen.findByTestId('audit-detail-drawer');
    expect(within(drawer).getByTestId('audit-drawer-request-dsl')).toHaveTextContent(
      '"net_revenue"',
    );
    expect(within(drawer).getByTestId('audit-drawer-compiled-sql').textContent).toContain(
      'SELECT region',
    );

    firstRender.unmount();

    // Now test platform_admin with can_view_compiled_sql = false
    const platformUrls: string[] = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url =
        typeof input === 'string'
          ? input
          : input instanceof Request
            ? input.url
            : String(input);
      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse(
          makeCaller({
            is_admin: true,
            is_platform_admin: true,
            can_view_compiled_sql: false,
          }),
        );
      }
      if (url.includes('/api/v1/admin/audit/queries')) {
        platformUrls.push(url);
        return jsonResponse({
          items: [makeAuditEntry({ query_id: 'q-masked-1', tenant_id: 'beta', compiled_sql: null })],
          total: 1,
          limit: 20,
          offset: 0,
        } satisfies AuditQueryPage);
      }
      return jsonResponse({ detail: 'not found' }, 404);
    });

    renderApp(['/audit']);

    // Platform admin sees tenant_id filter
    const tenantInput = await screen.findByLabelText(/Tenant ID/i);
    await user.type(tenantInput, 'beta');
    await user.click(screen.getByTestId('audit-apply-filters'));

    await waitFor(() => {
      expect(platformUrls.some((u) => u.includes('tenant_id=beta'))).toBe(true);
    });

    // Opening drawer shows masked SQL notice
    await user.click(await screen.findByTestId('audit-row-q-masked-1'));
    const maskedNotice = await screen.findByTestId('audit-sql-masked-notice');
    expect(maskedNotice).toHaveTextContent('Compiled SQL Masked by Caller Role');
    expect(screen.queryByTestId('audit-drawer-compiled-sql')).not.toBeInTheDocument();
  });
});

describe('ExploratoryDslBuilderPanel', () => {
  it('builds an unverified exploratory dry run from discovery metadata only', async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const onExecute = vi.fn();
    const dsl: ExploratoryQueryDSL = {
      domain: 'commerce',
      root_entity: 'orders',
      purpose: { user_question: '', reason: '', considered_metrics: [] },
      aggregations: [{ function: 'count_rows', field: null, alias: 'order_count', filters: [] }],
      dimensions: [], filters: [], having: [], join_hints: {}, order_by: [], limit: 100, dry_run: false,
    };
    render(
      <I18nProvider><ExploratoryDslBuilderPanel
        dsl={dsl}
        onChange={onChange}
        onExecute={onExecute}
        isExecuting={false}
        metadata={{ domains: [{ domain: 'commerce', limits: {}, entities: [{ name: 'orders', available: true, dimensions: [{ name: 'region', type: 'string', functions: ['count_distinct'] }], measures: [{ name: 'amount', type: 'decimal', functions: ['sum', 'avg'] }] }] }] }}
      /></I18nProvider>,
    );

    expect(screen.getByTestId('exploratory-root-entity')).toHaveValue('orders');
    expect(screen.queryByRole('option', { name: /hidden/i })).not.toBeInTheDocument();
    await user.click(screen.getByTestId('exploratory-dry-run-btn'));
    expect(onExecute).toHaveBeenCalledWith(expect.objectContaining({
      root_entity: 'orders', dry_run: true,
    }), true);
  });

  it('disables and prevents visual and raw JSON execution when discovery metadata is absent', async () => {
    const user = userEvent.setup();
    const onExecute = vi.fn();
    render(
      <I18nProvider><ExploratoryDslBuilderPanel
        dsl={{ domain: 'commerce', root_entity: 'orders', purpose: { user_question: 'x', reason: 'y', considered_metrics: [] }, aggregations: [{ function: 'count_rows', field: null, alias: 'orders', filters: [] }] }}
        onChange={vi.fn()} onExecute={onExecute} isExecuting={false} metadata={null}
      /></I18nProvider>,
    );

    expect(screen.getByTestId('exploratory-execute-btn')).toBeDisabled();
    expect(screen.getByTestId('exploratory-dry-run-btn')).toBeDisabled();
    await user.click(screen.getByTestId('exploratory-dry-run-btn'));
    await user.click(screen.getByTestId('exploratory-mode-json'));
    const editor = await screen.findByTestId('exploratory-json-input');
    await user.clear(editor);
    await user.paste('{"domain":"commerce","root_entity":"orders","purpose":{},"aggregations":[{}]}');
    await user.click(screen.getByTestId('exploratory-execute-btn'));
    expect(onExecute).not.toHaveBeenCalled();
  });
});
