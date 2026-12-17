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
import { parseDomainBundleYaml, scaffoldEntityYaml } from '../lib/yamlParser';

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
    allowed_tenants: [],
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

  it('loads domains, exports YAML bundle into editor, switches files, and renders graph & asset inspector', async () => {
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
      return jsonResponse({ detail: 'not found' }, 404);
    });

    renderStudio();

    // Domain selector & exported YAML loaded into CodeMirror editor
    await screen.findByRole('tab', { name: /entities\/customers\.yaml/i });
    const editorContainer = await screen.findByTestId('yaml-code-editor');
    expect(editorContainer).toHaveAttribute('data-active-file', 'domain.yaml');
    await waitFor(() => {
      expect(editorContainer.textContent).toContain('domain: commerce');
    });

    // React Flow graph renders entity nodes
    expect(await screen.findByTestId('graph-entity-node-orders')).toBeInTheDocument();
    expect(screen.getByTestId('graph-entity-node-customers')).toBeInTheDocument();

    // Clicking a node selects it in synchronized state, and Asset Inspector shows badges/metrics/glossary
    fireEvent.click(screen.getByTestId('graph-entity-node-customers'));
    await user.click(screen.getByRole('tab', { name: /Asset Inspector/i }));

    const inspector = await screen.findByTestId('model-asset-inspector');
    expect(within(inspector).getByTestId('inspector-entity-orders')).toBeInTheDocument();
    expect(within(inspector).getByText('hidden')).toBeInTheDocument();
    expect(within(inspector).getByText('pii_mask')).toBeInTheDocument();
    expect(within(inspector).getByText('partition')).toBeInTheDocument();
    expect(within(inspector).getByTestId('inspector-metric-total_revenue')).toHaveTextContent('atomic');
    expect(within(inspector).getByTestId('inspector-metric-vip_revenue')).toHaveTextContent('derived');
    expect(within(inspector).getByTestId('inspector-metric-revenue_per_order')).toHaveTextContent('composite');
    expect(within(inspector).getByText('GMV')).toBeInTheDocument();
    expect(within(inspector).getByText('What is total revenue by customer tier?')).toBeInTheDocument();

    // Switch active file tab
    await user.click(screen.getByRole('tab', { name: /entities\/customers\.yaml/i }));
    expect(screen.getByTestId('yaml-code-editor')).toHaveAttribute(
      'data-active-file',
      'entities/customers.yaml',
    );
    await waitFor(() => {
      expect(screen.getByTestId('yaml-code-editor').textContent).toContain('dim_customers');
    });
  });

  it('scaffolds YAML from a crawled table snapshot and inserts it into the editor', async () => {
    const user = userEvent.setup();
    const ds = makeDatasource();
    const snapshots: StoredTableSnapshot[] = [
      {
        schema_name: 'public',
        table_name: 'fact_orders',
        table_comment: 'Order facts',
        columns_json: [
          { name: 'order_id', type: 'bigint', nullable: false, comment: 'Order ID', is_pk: true },
          { name: 'created_at', type: 'date', nullable: false, comment: 'Order date', is_pk: false },
          { name: 'order_amount', type: 'numeric(12,2)', nullable: true, comment: null, is_pk: false },
        ],
        partition_info: { type: 'RANGE', columns: ['created_at'] },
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

    await user.click(within(contextBanner).getByRole('button', { name: /Scaffold from Table/i }));
    const modal = await screen.findByRole('dialog');

    await within(modal).findByRole('option', { name: /public\.fact_orders/i });
    const entityInput = within(modal).getByLabelText(/Entity Name/i);
    await user.clear(entityInput);
    await user.type(entityInput, 'orders');

    const previewPre = within(modal).getByTestId('scaffold-yaml-preview');
    expect(previewPre).toHaveTextContent('primary_key: order_id');
    expect(previewPre).toHaveTextContent('default_time_dimension: created_at');
    expect(previewPre).toHaveTextContent('expression: COUNT(order_id)');
    expect(previewPre).toHaveTextContent('expression: SUM(order_amount)');

    await user.click(within(modal).getByRole('button', { name: /Insert into Editor/i }));

    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    });

    expect(await screen.findByTestId('graph-entity-node-orders')).toBeInTheDocument();
    expect(screen.getByTestId('yaml-code-editor').textContent).toContain('primary_key: order_id');
  });

  it('runs FR-203 Validate, displays line-numbered diagnostics, and jumps to target file & line', async () => {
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
    await screen.findByRole('tab', { name: /entities\/customers\.yaml/i });

    await user.click(screen.getByRole('button', { name: /Validate \(FR-203\)/i }));

    const statusBadge = await screen.findByTestId('validation-status-badge');
    expect(statusBadge).toHaveTextContent('Validation Failed');
    expect(validatePayloadCaptured).toHaveProperty('files');

    const issueBtn = await screen.findByTestId('diagnostic-issue-0');
    expect(issueBtn).toHaveTextContent('[ERROR] VAL-002 (entities/customers.yaml:6)');
    expect(issueBtn).toHaveTextContent("Entity 'customers' primary_key 'customer_id' is invalid.");

    // Clicking the diagnostic jumps editor to entities/customers.yaml line 6
    await user.click(issueBtn);
    await waitFor(() => {
      const editor = screen.getByTestId('yaml-code-editor');
      expect(editor).toHaveAttribute('data-active-file', 'entities/customers.yaml');
      expect(editor).toHaveAttribute('data-active-line', '6');
    });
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
    await screen.findByRole('tab', { name: /entities\/customers\.yaml/i });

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
});
