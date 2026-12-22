import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import type {
  CallerIdentity,
  DatasourcePublic,
  DomainSummary,
  ModelVersionSummary,
  StoredTableSnapshot,
} from '../lib/api';
import { AuthProvider } from '../lib/auth';
import { I18nProvider } from '../lib/i18n';
import { ThemeProvider } from '../lib/theme';
import {
  parseDomainBundleYaml,
  parseJoinExpression,
  removeEntityFromBundle,
  removeRelationshipFromBundle,
  scaffoldEntityYaml,
  upsertRelationshipInBundle,
} from '../lib/yamlParser';

function renderStudio(initialEntries: string[] = ['/models']) {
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
    trace_id: 'trace-models-1',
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
    secret_kid: 'kid-1',
    ssl_mode: 'require',
    pool_config: {},
    max_limit_rows: 500,
    query_timeout_sec: 30,
    config_hash: 'hash-1',
    created_at: '2026-12-17T00:00:00Z',
    updated_at: '2026-12-17T01:00:00Z',
    ...overrides,
  };
}

function makeDomainSummary(overrides: Partial<DomainSummary> = {}): DomainSummary {
  return {
    domain: 'commerce',
    display_name: 'Commerce Analytics',
    tenant_id: 'acme',
    datasource_id: '11111111-1111-1111-1111-111111111111',
    datasource_name: 'pg_analytics',
    published_version_id: 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa',
    version_num: 3,
    checksum_sha256: 'abc123def456abc123def456abc123def456abc123def456abc123def456abcd',
    updated_at: '2026-12-17T02:00:00Z',
    ...overrides,
  };
}

const SAMPLE_MULTI_FILE_BUNDLE: Record<string, string> = {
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
      - name: created_at
        column: created_at
        type: date
      - name: internal_flag
        column: internal_flag
        type: boolean
        hidden: true
    measures:
      - name: amount
        column: amount
        type: decimal
    relationships:
      - name: customer
        target_entity: customers
        cardinality: many_to_one
        join_on: orders.customer_id = customers.customer_id
metrics:
  - name: total_revenue
    type: atomic
    entity: orders
    expression: SUM(amount)
  - name: vip_revenue
    type: derived
    base_metric: total_revenue
    filters:
      - "customers.tier = 'VIP'"
  - name: revenue_per_order
    type: composite
    expression: total_revenue / order_count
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
      - name: email
        column: email
        type: string
        sensitivity: pii_mask
      - name: tier
        column: tier
        type: string
`,
  'glossary.yaml': `glossary:
  - term: GMV
    synonyms:
      - Gross Merchandise Value
    mapped_metrics:
      - total_revenue
    definition: Total confirmed order amount
`,
  'verified_queries.yaml': `verified_queries:
  - id: vq_1
    question: What is total revenue by customer tier?
    dsl:
      domain: commerce
      metrics:
        - total_revenue
      dimensions:
        - customers.tier
`,
};

describe('ModelsStudioPage & YAML Modeling Utilities', () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem('sl_locale', 'en-US');
    sessionStorage.setItem('sl_bearer_token', 'admin-jwt');
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('parses multi-file YAML bundles and scaffolds valid YAML from table snapshots', () => {
    const preview = parseDomainBundleYaml(SAMPLE_MULTI_FILE_BUNDLE);
    expect(preview.parseError).toBeNull();
    expect(preview.domain).toBe('commerce');
    expect(preview.datasource).toBe('pg_analytics');
    expect(preview.entities.map((e) => e.name)).toEqual(['orders', 'customers']);
    expect(preview.relationships).toHaveLength(1);
    expect(preview.relationships[0]).toMatchObject({
      sourceEntity: 'orders',
      targetEntity: 'customers',
      cardinality: 'many_to_one',
      joinOn: 'orders.customer_id = customers.customer_id',
    });
    expect(preview.metrics).toHaveLength(3);
    expect(preview.glossary).toHaveLength(1);
    expect(preview.verifiedQueries).toHaveLength(1);

    const ordersEntity = preview.entities[0];
    expect(ordersEntity.dimensions.find((d) => d.name === 'created_at')?.isPartition).toBe(true);
    expect(ordersEntity.dimensions.find((d) => d.name === 'internal_flag')?.hidden).toBe(true);

    const snapshot: StoredTableSnapshot = {
      schema_name: 'dwd',
      table_name: 'fact_sales',
      table_comment: 'Daily sales facts',
      columns_json: [
        { name: 'sale_id', type: 'bigint', nullable: false, comment: 'Sale ID', is_pk: true },
        { name: 'sale_date', type: 'date', nullable: false, comment: 'Sale date', is_pk: false },
        { name: 'region', type: 'varchar(64)', nullable: true, comment: null, is_pk: false },
        { name: 'net_amount', type: 'numeric(14,2)', nullable: false, comment: 'Net USD', is_pk: false },
      ],
      partition_info: { type: 'RANGE', columns: ['sale_date'] },
      crawled_at: '2026-12-17T02:00:00Z',
    };

    const scaffolded = scaffoldEntityYaml({
      domain: 'sales_mart',
      datasourceName: 'pg_analytics',
      snapshot,
      entityName: 'sales',
    });
    const parsedScaffold = parseDomainBundleYaml({ 'domain.yaml': scaffolded });
    expect(parsedScaffold.parseError).toBeNull();
    expect(parsedScaffold.domain).toBe('sales_mart');
    expect(parsedScaffold.datasource).toBe('pg_analytics');
    expect(parsedScaffold.entities).toHaveLength(1);
    expect(parsedScaffold.entities[0]).toMatchObject({
      name: 'sales',
      primaryKey: 'sale_id',
      defaultTimeDimension: 'sale_date',
      physicalTable: 'dwd.fact_sales',
      partitionColumn: 'sale_date',
    });
    expect(parsedScaffold.entities[0].measures.map((m) => m.name)).toContain('net_amount');
    expect(parsedScaffold.metrics).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          name: 'sales_count',
          type: 'atomic',
          entity: 'sales',
          expression: 'COUNT(sale_id)',
        }),
        expect.objectContaining({
          name: 'total_net_amount',
          type: 'atomic',
          entity: 'sales',
          expression: 'SUM(net_amount)',
        }),
      ]),
    );
  });

  it('hides YAML by default, renders expanded graph fields & visual inspector, and opens YAML drawer on demand', async () => {
    const user = userEvent.setup();
    const ds = makeDatasource();
    const domainSummary = makeDomainSummary();

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse(makeCaller());
      }
      if (url.endsWith('/api/v1/admin/datasources')) {
        return jsonResponse([ds]);
      }
      if (url.endsWith('/api/v1/admin/models')) {
        return jsonResponse([domainSummary]);
      }
      if (url.endsWith('/api/v1/admin/models/commerce/export')) {
        return jsonResponse({
          domain: 'commerce',
          version_num: 3,
          checksum_sha256: domainSummary.checksum_sha256,
          tenant_id: 'acme',
          files: SAMPLE_MULTI_FILE_BUNDLE,
        });
      }
      if (url.endsWith(`/api/v1/admin/datasources/${ds.id}/snapshots`)) {
        return jsonResponse([]);
      }
      return jsonResponse({ detail: 'not found' }, 404);
    });

    renderStudio();

    // React Flow graph renders entity nodes + expanded field connector rows on load
    expect(await screen.findByTestId('graph-entity-node-orders')).toBeInTheDocument();
    expect(screen.getByTestId('graph-entity-node-customers')).toBeInTheDocument();
    expect(screen.getByTestId('graph-field-row-orders-order_id')).toBeInTheDocument();
    expect(screen.getByTestId('graph-field-row-customers-email')).toBeInTheDocument();

    // YAML editor & drawer are hidden by default
    expect(screen.queryByTestId('yaml-source-drawer')).not.toBeInTheDocument();
    expect(screen.queryByTestId('yaml-code-editor')).not.toBeInTheDocument();

    // Inspector overview shows entities + badges, Metrics tab, and Glossary tab visually
    const inspector = await screen.findByTestId('model-asset-inspector');
    expect(within(inspector).getByTestId('inspector-entity-orders')).toBeInTheDocument();
    expect(within(inspector).getByText('hidden')).toBeInTheDocument();
    expect(within(inspector).getByText('pii_mask')).toBeInTheDocument();
    expect(within(inspector).getByText('partition')).toBeInTheDocument();

    await user.click(screen.getByTestId('inspector-tab-metrics'));
    expect(within(inspector).getByTestId('inspector-metric-total_revenue')).toHaveTextContent('atomic');
    expect(within(inspector).getByTestId('inspector-metric-vip_revenue')).toHaveTextContent('derived');
    expect(within(inspector).getByTestId('inspector-metric-revenue_per_order')).toHaveTextContent('composite');

    await user.click(screen.getByTestId('inspector-tab-glossary'));
    expect(within(inspector).getByText('GMV')).toBeInTheDocument();

    await user.click(screen.getByTestId('inspector-tab-domain'));
    expect(within(inspector).getByText('What is total revenue by customer tier?')).toBeInTheDocument();

    // Power users can toggle the YAML drawer open and switch bundle files
    await user.click(screen.getByTestId('toggle-yaml-drawer-btn'));
    const drawer = await screen.findByTestId('yaml-source-drawer');
    const editorContainer = within(drawer).getByTestId('yaml-code-editor');
    expect(editorContainer).toHaveAttribute('data-active-file', 'domain.yaml');
    await waitFor(() => {
      expect(editorContainer.textContent).toContain('domain: commerce');
    });

    await user.click(within(drawer).getByRole('tab', { name: /entities\/customers\.yaml/i }));
    expect(within(drawer).getByTestId('yaml-code-editor')).toHaveAttribute(
      'data-active-file',
      'entities/customers.yaml',
    );
    await waitFor(() => {
      expect(within(drawer).getByTestId('yaml-code-editor').textContent).toContain('dim_customers');
    });
  });

  it('scaffolds entities visually from table snapshots (modal & left palette) without exposing raw YAML by default', async () => {
    const user = userEvent.setup();
    const ds = makeDatasource();
    const snapshots: StoredTableSnapshot[] = [
      {
        schema_name: 'public',
        table_name: 'fact_orders',
        table_comment: 'Order facts',
        columns_json: [
          { name: 'order_id', type: 'bigint', nullable: false, comment: 'Order ID', is_pk: true },
          { name: 'customer_id', type: 'bigint', nullable: false, comment: 'Customer FK', is_pk: false },
          { name: 'created_at', type: 'date', nullable: false, comment: 'Order date', is_pk: false },
          { name: 'order_amount', type: 'numeric(12,2)', nullable: true, comment: null, is_pk: false },
        ],
        partition_info: { type: 'RANGE', columns: ['created_at'] },
        crawled_at: '2026-12-17T02:00:00Z',
      },
      {
        schema_name: 'public',
        table_name: 'dim_customers',
        table_comment: 'Customers',
        columns_json: [
          { name: 'customer_id', type: 'bigint', nullable: false, comment: 'Customer PK', is_pk: true },
          { name: 'tier', type: 'varchar(32)', nullable: true, comment: null, is_pk: false },
        ],
        partition_info: null,
        crawled_at: '2026-12-17T02:00:00Z',
      },
    ];

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse(makeCaller());
      }
      if (url.endsWith('/api/v1/admin/datasources')) {
        return jsonResponse([ds]);
      }
      if (url.endsWith('/api/v1/admin/models')) {
        return jsonResponse([]);
      }
      if (url.endsWith(`/api/v1/admin/datasources/${ds.id}/snapshots`)) {
        return jsonResponse(snapshots);
      }
      return jsonResponse({ detail: 'not found' }, 404);
    });

    renderStudio([`/models?datasource=${ds.id}`]);

    const contextBanner = await screen.findByTestId('datasource-context-banner');
    expect(contextBanner).toHaveTextContent('pg_analytics');

    // Add first table via Scaffold modal (visual preview shown, YAML preview hidden by default)
    await user.click(within(contextBanner).getByRole('button', { name: /Scaffold from Table/i }));
    const modal = await screen.findByRole('dialog');

    await within(modal).findByRole('option', { name: /public\.fact_orders/i });
    const entityInput = within(modal).getByLabelText(/Entity Name/i);
    await user.clear(entityInput);
    await user.type(entityInput, 'orders');

    const visualPreview = within(modal).getByTestId('scaffold-visual-preview');
    expect(visualPreview).toHaveTextContent('Primary Key: order_id');
    expect(visualPreview).toHaveTextContent('Default Time Dim: created_at');
    expect(visualPreview).toHaveTextContent('orders_count = COUNT(order_id)');
    expect(visualPreview).toHaveTextContent('total_order_amount = SUM(order_amount)');
    expect(within(modal).queryByTestId('scaffold-yaml-preview')).not.toBeInTheDocument();

    await user.click(within(modal).getByRole('button', { name: /Add to Model/i }));

    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    });
    expect(await screen.findByTestId('graph-entity-node-orders')).toBeInTheDocument();

    // Add second table directly from left Tables Palette
    const addDimCustomersBtn = await screen.findByTestId('palette-add-table-public.dim_customers');
    await user.click(addDimCustomersBtn);
    expect(await screen.findByTestId('graph-entity-node-dim_customers')).toBeInTheDocument();
  });

  it('supports visual editing of entities, relationships, metrics, and glossary without touching YAML', async () => {
    const user = userEvent.setup();
    const ds = makeDatasource();
    const domainSummary = makeDomainSummary();
    let validatedFiles: Record<string, string> | null = null;

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      const method = (init?.method ?? 'GET').toUpperCase();
      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse(makeCaller());
      }
      if (url.endsWith('/api/v1/admin/datasources')) {
        return jsonResponse([ds]);
      }
      if (url.endsWith('/api/v1/admin/models')) {
        return jsonResponse([domainSummary]);
      }
      if (url.endsWith('/api/v1/admin/models/commerce/export')) {
        return jsonResponse({
          domain: 'commerce',
          files: SAMPLE_MULTI_FILE_BUNDLE,
        });
      }
      if (url.endsWith(`/api/v1/admin/datasources/${ds.id}/snapshots`)) {
        return jsonResponse([]);
      }
      if (url.endsWith('/api/v1/admin/models/commerce/validate') && method === 'POST') {
        const body = JSON.parse(String(init?.body)) as { files: Record<string, string> };
        validatedFiles = body.files;
        return jsonResponse({ valid: true, error_count: 0, warning_count: 0, issues: [] });
      }
      return jsonResponse({ detail: 'not found' }, 404);
    });

    renderStudio();
    expect(await screen.findByTestId('graph-entity-node-orders')).toBeInTheDocument();

    // 1. Click 'orders' entity node -> opens EntityEditor in right pane
    fireEvent.click(screen.getByTestId('graph-entity-node-orders'));
    const entityEditor = await screen.findByTestId('entity-editor');
    expect(entityEditor).toHaveTextContent('orders');

    // New mandatory-filter rows retain their DOM identity while their name changes.
    await user.click(within(entityEditor).getByRole('button', { name: /Add mandatory filter/i }));
    const mandatoryFilterName = within(entityEditor).getByLabelText('Name 1');
    await user.type(mandatoryFilterName, 'exclude_test');
    expect(mandatoryFilterName).toHaveValue('exclude_test');
    expect(mandatoryFilterName).toHaveFocus();

    // Add a new dimension and toggle pii_mask
    await user.type(within(entityEditor).getByPlaceholderText(/New dimension/i), 'sales_channel');
    await user.click(within(entityEditor).getAllByRole('button', { name: /^Add$/i })[0]);
    expect(await within(entityEditor).findByTestId('entity-dim-row-sales_channel')).toBeInTheDocument();

    // Click existing relationship in EntityEditor -> opens RelationshipEditor
    await user.click(within(entityEditor).getByRole('button', { name: /customer\s*→\s*customers/i }));
    const relEditor = await screen.findByTestId('relationship-editor');
    await user.selectOptions(within(relEditor).getByLabelText(/Join Type/i), 'inner');
    await user.click(within(relEditor).getByTestId('save-relationship-btn'));

    // 2. Add a new Metric visually
    await user.click(screen.getByTestId('inspector-tab-metrics'));
    await user.click(screen.getByTestId('add-metric-btn'));
    const metricForm = await screen.findByTestId('metric-editor-form');
    await user.type(within(metricForm).getByLabelText(/Metric Name/i), 'order_count');
    await user.type(within(metricForm).getByLabelText(/^Expression$/i), 'COUNT(order_id)');
    await user.click(within(metricForm).getByTestId('save-metric-btn'));
    expect(await screen.findByTestId('inspector-metric-order_count')).toBeInTheDocument();

    // 3. Add a new Glossary term visually
    await user.click(screen.getByTestId('inspector-tab-glossary'));
    await user.click(screen.getByTestId('add-glossary-btn'));
    const glossaryForm = await screen.findByTestId('glossary-editor-form');
    await user.type(within(glossaryForm).getByLabelText(/^Term$/i), 'AOV');
    await user.type(within(glossaryForm).getByLabelText(/Synonyms/i), 'Average Order Value');
    await user.click(within(glossaryForm).getByTestId('save-glossary-btn'));
    expect(await screen.findByTestId('inspector-glossary-AOV')).toBeInTheDocument();

    // Validate and assert all visual changes synced back to multi-file bundle cleanly
    await user.click(screen.getByRole('button', { name: /Validate \(FR-203\)/i }));
    expect(await screen.findByTestId('validation-status-badge')).toHaveTextContent('Valid');

    expect(validatedFiles).not.toBeNull();
    const parsedAfter = parseDomainBundleYaml(validatedFiles!);
    expect(parsedAfter.parseError).toBeNull();
    expect(parsedAfter.entities.find((e) => e.name === 'orders')?.dimensions.map((d) => d.name)).toContain(
      'sales_channel',
    );
    expect(parsedAfter.relationships[0].joinType).toBe('inner');
    expect(parsedAfter.metrics.map((m) => m.name)).toContain('order_count');
    expect(parsedAfter.glossary.map((g) => g.term)).toContain('AOV');
  });

  it('runs FR-203 Validate, focuses visual assets, and opens YAML drawer on Jump to line', async () => {
    const user = userEvent.setup();
    const ds = makeDatasource();
    const domainSummary = makeDomainSummary();
    let validatePayloadCaptured: Record<string, unknown> | null = null;

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      const method = (init?.method ?? 'GET').toUpperCase();

      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse(makeCaller());
      }
      if (url.endsWith('/api/v1/admin/datasources')) {
        return jsonResponse([ds]);
      }
      if (url.endsWith('/api/v1/admin/models')) {
        return jsonResponse([domainSummary]);
      }
      if (url.endsWith('/api/v1/admin/models/commerce/export')) {
        return jsonResponse({
          domain: 'commerce',
          files: SAMPLE_MULTI_FILE_BUNDLE,
        });
      }
      if (url.endsWith(`/api/v1/admin/datasources/${ds.id}/snapshots`)) {
        return jsonResponse([]);
      }
      if (url.endsWith('/api/v1/admin/models/commerce/validate') && method === 'POST') {
        validatePayloadCaptured = JSON.parse(String(init?.body)) as Record<string, unknown>;
        return jsonResponse({
          valid: false,
          error_count: 1,
          warning_count: 0,
          issues: [
            {
              rule_id: 'VAL-002',
              severity: 'ERROR',
              message: "Entity 'customers' primary_key 'customer_id' is invalid.",
              file_path: 'entities/customers.yaml',
              line: 6,
              asset_id: 'customers',
              remediation: 'Verify primary_key matches a declared dimension.',
            },
          ],
        });
      }
      return jsonResponse({ detail: 'not found' }, 404);
    });

    renderStudio();
    expect(await screen.findByTestId('graph-entity-node-orders')).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /Validate \(FR-203\)/i }));

    const statusBadge = await screen.findByTestId('validation-status-badge');
    expect(statusBadge).toHaveTextContent('Validation Failed');
    expect(validatePayloadCaptured).toHaveProperty('files');

    const issueCard = await screen.findByTestId('diagnostic-issue-0');
    expect(issueCard).toHaveTextContent('[ERROR] VAL-002 (entities/customers.yaml:6)');
    expect(issueCard).toHaveTextContent("Entity 'customers' primary_key 'customer_id' is invalid.");

    // Clicking the issue focuses 'customers' visually in EntityEditor
    await user.click(within(issueCard).getByText(/Entity 'customers'/i));
    expect(await screen.findByTestId('entity-editor')).toHaveTextContent('customers');
    expect(screen.queryByTestId('yaml-source-drawer')).not.toBeInTheDocument();

    // Clicking Jump to line opens the YAML Drawer scrolled to entities/customers.yaml line 6
    await user.click(screen.getByTestId('diagnostic-yaml-jump-0'));
    const drawer = await screen.findByTestId('yaml-source-drawer');
    const editor = within(drawer).getByTestId('yaml-code-editor');
    expect(editor).toHaveAttribute('data-active-file', 'entities/customers.yaml');
    expect(editor).toHaveAttribute('data-active-line', '6');
  });

  it('publishes domain showing version_num, assets_indexed, embedding warnings, version history, and triggers Export download', async () => {
    const user = userEvent.setup();
    const ds = makeDatasource();
    const domainSummary = makeDomainSummary();
    const versions: ModelVersionSummary[] = [
      {
        id: 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',
        version_num: 4,
        status: 'published',
        checksum_sha256: 'deadbeef1234deadbeef1234deadbeef1234deadbeef1234deadbeef1234dead',
        created_by: 'alice-admin',
        published_at: '2026-12-17T03:00:00Z',
        created_at: '2026-12-17T03:00:00Z',
      },
    ];

    const origCreateObjectUrl = URL.createObjectURL;
    const origRevokeObjectUrl = URL.revokeObjectURL;
    const createObjectUrlSpy = vi.fn(() => 'blob:mock-yaml-download');
    const revokeObjectUrlSpy = vi.fn();
    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      writable: true,
      value: createObjectUrlSpy,
    });
    Object.defineProperty(URL, 'revokeObjectURL', {
      configurable: true,
      writable: true,
      value: revokeObjectUrlSpy,
    });
    const anchorClickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(() => {});

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      const method = (init?.method ?? 'GET').toUpperCase();

      if (url.endsWith('/api/v1/auth/me')) {
        return jsonResponse(makeCaller());
      }
      if (url.endsWith('/api/v1/admin/datasources')) {
        return jsonResponse([ds]);
      }
      if (url.endsWith('/api/v1/admin/models')) {
        return jsonResponse([domainSummary]);
      }
      if (url.endsWith('/api/v1/admin/models/commerce/export')) {
        return jsonResponse({
          domain: 'commerce',
          files: SAMPLE_MULTI_FILE_BUNDLE,
        });
      }
      if (url.endsWith(`/api/v1/admin/datasources/${ds.id}/snapshots`)) {
        return jsonResponse([]);
      }
      if (url.endsWith('/api/v1/admin/models/commerce/publish') && method === 'POST') {
        return jsonResponse({
          domain: 'commerce',
          version_id: 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb',
          version_num: 4,
          checksum_sha256: 'deadbeef1234deadbeef1234deadbeef1234deadbeef1234deadbeef1234dead',
          assets_indexed: 6,
          warnings: [
            'EmbeddingClient is not configured; published assets without vector embeddings (lexical fallback active).',
          ],
        });
      }
      if (url.endsWith('/api/v1/admin/models/commerce/versions') && method === 'GET') {
        return jsonResponse(versions);
      }
      return jsonResponse({ detail: 'not found' }, 404);
    });

    renderStudio();
    expect(await screen.findByTestId('graph-entity-node-orders')).toBeInTheDocument();

    // Publish
    await user.click(screen.getByRole('button', { name: /^Publish$/i }));

    const publishBanner = await screen.findByTestId('publish-result-banner');
    expect(publishBanner).toHaveTextContent('v4');
    expect(publishBanner).toHaveTextContent('Assets Indexed: 6');
    expect(publishBanner).toHaveTextContent('deadbeef1234');

    const warningCallout = await screen.findByTestId('embedding-warning-callout');
    expect(warningCallout).toHaveTextContent('Embedding Fallback Warning');
    expect(warningCallout).toHaveTextContent('lexical fallback active');

    // Version history drawer
    await user.click(screen.getByRole('button', { name: /Version History/i }));
    const drawer = await screen.findByRole('dialog');
    expect(await within(drawer).findByText('v4')).toBeInTheDocument();
    expect(within(drawer).getByText('published')).toBeInTheDocument();
    expect(within(drawer).getByText(/alice-admin/)).toBeInTheDocument();
    await user.click(within(drawer).getByRole('button', { name: /Close/i }));

    // Export YAML bundle download
    await user.click(screen.getByRole('button', { name: /Export YAML/i }));
    expect(createObjectUrlSpy).toHaveBeenCalledTimes(1);
    expect(anchorClickSpy).toHaveBeenCalledTimes(1);
    expect(revokeObjectUrlSpy).toHaveBeenCalledWith('blob:mock-yaml-download');

    Object.defineProperty(URL, 'createObjectURL', {
      configurable: true,
      writable: true,
      value: origCreateObjectUrl,
    });
    Object.defineProperty(URL, 'revokeObjectURL', {
      configurable: true,
      writable: true,
      value: origRevokeObjectUrl,
    });
  });

  it('handles multi-file relationship upsert/delete, entity cascade cleanup, and table drag-drop onto canvas', async () => {
    // Verify multi-file relationship mutation helpers preserve entities/customers.yaml & domain.yaml
    expect(parseJoinExpression('orders.customer_id = customers.customer_id', 'orders', 'customers')).toEqual({
      sourceColumn: 'customer_id',
      targetColumn: 'customer_id',
    });

    const addedRel = upsertRelationshipInBundle(SAMPLE_MULTI_FILE_BUNDLE, 'orders', null, {
      name: 'billing_customer',
      targetEntity: 'customers',
      cardinality: 'many_to_one',
      joinOn: 'orders.billing_id = customers.customer_id',
      joinType: 'inner',
      isDefault: false,
    });
    const parsedAdded = parseDomainBundleYaml(addedRel);
    expect(parsedAdded.parseError).toBeNull();
    expect(parsedAdded.relationships).toHaveLength(2);
    expect(addedRel['entities/customers.yaml']).toBe(SAMPLE_MULTI_FILE_BUNDLE['entities/customers.yaml']);

    const removedRel = removeRelationshipFromBundle(addedRel, 'orders', 'billing_customer', 'customers');
    expect(parseDomainBundleYaml(removedRel).relationships).toHaveLength(1);

    // Deleting target entity removes dangling relationships on source entity
    const cleaned = removeEntityFromBundle(addedRel, 'customers');
    const parsedCleaned = parseDomainBundleYaml(cleaned);
    expect(parsedCleaned.entities.map((e) => e.name)).toEqual(['orders']);
    expect(parsedCleaned.relationships).toHaveLength(0);

    // Render studio and drop a crawled table onto the ReactFlow canvas
    const ds = makeDatasource();
    const domainSummary = makeDomainSummary();
    const snapshots: StoredTableSnapshot[] = [
      {
        schema_name: 'public',
        table_name: 'dim_products',
        table_comment: 'Products',
        columns_json: [
          { name: 'product_id', type: 'bigint', nullable: false, comment: 'Product PK', is_pk: true },
          { name: 'category', type: 'varchar(64)', nullable: true, comment: null, is_pk: false },
        ],
        partition_info: null,
        crawled_at: '2026-12-17T02:00:00Z',
      },
    ];

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = typeof input === 'string' ? input : input instanceof Request ? input.url : String(input);
      if (url.endsWith('/api/v1/auth/me')) return jsonResponse(makeCaller());
      if (url.endsWith('/api/v1/admin/datasources')) return jsonResponse([ds]);
      if (url.endsWith('/api/v1/admin/models')) return jsonResponse([domainSummary]);
      if (url.endsWith('/api/v1/admin/models/commerce/export')) {
        return jsonResponse({ domain: 'commerce', files: SAMPLE_MULTI_FILE_BUNDLE });
      }
      if (url.endsWith(`/api/v1/admin/datasources/${ds.id}/snapshots`)) {
        return jsonResponse(snapshots);
      }
      return jsonResponse({ detail: 'not found' }, 404);
    });

    renderStudio();
    await screen.findByTestId('graph-entity-node-orders');
    const canvas = await screen.findByTestId('model-graph-view');
    await screen.findByTestId('palette-table-public.dim_products');

    const dropPayload = JSON.stringify({
      snapshot: snapshots[0],
      datasourceName: ds.name,
      datasourceId: ds.id,
    });
    fireEvent.drop(canvas, {
      clientX: 300,
      clientY: 220,
      dataTransfer: {
        getData: (mime: string) =>
          mime === 'application/x-sl-table-snapshot' ? dropPayload : '',
      },
    });

    expect(await screen.findByTestId('graph-entity-node-dim_products')).toBeInTheDocument();
  });
});

describe('Exploratory policy YAML editing', () => {
  it('parses restrictive defaults and persists domain, entity, and measure policies without removing legacy fields', async () => {
    const {
      parseDomainBundleYaml: parseBundle,
      updateDomainMetadataInBundle,
      upsertEntityInBundle,
    } = await import('../lib/yamlParser');

    const files = {
      'domain.yaml': `version: '1.0'
domain: commerce
datasource: pg_analytics
custom_domain_key: preserve-me
entities:
  - name: orders
    primary_key: order_id
    dimensions:
      - name: order_id
        column: order_id
        type: string
    measures:
      - name: amount
        column: amount
        type: decimal
        legacy_measure_key: preserve-me
`,
    };
    const defaults = parseBundle(files);
    expect(defaults.exploratory).toMatchObject({ enabled: false, allowedRoles: [] });
    expect(defaults.entities[0].exploratory).toMatchObject({ enabled: false, mandatoryFilters: [] });
    expect(defaults.entities[0].measures[0]).toMatchObject({
      allowExploratory: false,
      nonAdditive: false,
    });

    const withDomainPolicy = updateDomainMetadataInBundle(files, {
      exploratory: {
        enabled: true,
        allowedRoles: ['analyst'],
        maxRangeDays: 31,
        maxLimit: 500,
      },
    });
    const withEntityPolicy = upsertEntityInBundle(withDomainPolicy, 'orders', {
      primaryKey: 'order_id',
      dimensions: [{ name: 'order_id', column: 'order_id', type: 'string' }],
      measures: [{
        name: 'amount', column: 'amount', type: 'decimal', allowExploratory: true, nonAdditive: true,
      }],
      exploratory: {
        enabled: true,
        mandatoryFilters: [{ name: 'exclude_test', field: 'is_test', operator: 'eq', value: false }],
      },
    });

    expect(withEntityPolicy['domain.yaml']).toContain('custom_domain_key: preserve-me');
    expect(withEntityPolicy['domain.yaml']).toContain('legacy_measure_key: preserve-me');
    expect(parseBundle(withEntityPolicy)).toMatchObject({
      exploratory: { enabled: true, allowedRoles: ['analyst'], maxRangeDays: 31, maxLimit: 500 },
      entities: [{
        exploratory: {
          enabled: true,
          mandatoryFilters: [{ name: 'exclude_test', field: 'is_test', operator: 'eq', value: false }],
        },
        measures: [{ name: 'amount', allowExploratory: true, nonAdditive: true }],
      }],
    });
  });
});
