import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import type { AgentRunEvent } from '../lib/agentApi';
import type { CallerIdentity } from '../lib/api';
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

function jsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json', ...headers },
  });
}

/** SSE response whose body is deliberately split mid-frame across two chunks. */
function sseResponse(events: AgentRunEvent[], traceId = 'tr_agent_1') {
  const body = events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join('');
  const encoder = new TextEncoder();
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(encoder.encode(body.slice(0, 150)));
      controller.enqueue(encoder.encode(body.slice(150)));
      controller.close();
    },
  });
  return new Response(stream, {
    status: 200,
    headers: { 'Content-Type': 'text/event-stream', 'X-Trace-Id': traceId },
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

const searchResult = {
  event: 'tool_result',
  turn: 1,
  call_id: 'c1',
  tool: 'search_semantic_assets',
  status: 'success',
  duration_ms: 12,
  error_code: null,
  result: {
    entities: [],
    metrics: [{ domain: 'sales', name: 'gmv', display_name: 'GMV', entity: 'orders', type: 'atomic', description: null, unit: null, synonyms: [], score: 0.9 }],
    glossary: [],
    verified_queries: [],
    search_mode: 'hybrid',
    degraded: false,
  },
  llm_rows_shown: null,
} as const;

const governedExecution = {
  event: 'tool_result',
  turn: 2,
  call_id: 'c2',
  tool: 'execute_semantic_query',
  status: 'success',
  duration_ms: 40,
  error_code: null,
  result: {
    query_id: 'qry_1',
    trace_id: 'tr_agent_1',
    dry_run: false,
    columns: [{ name: 'gmv', type: 'decimal', role: 'metric', non_additive: false }],
    rows: [{ gmv: 42 }],
    row_count: 1,
    is_truncated: false,
    truncation_reason: null,
    execution_time_ms: 40,
    lineage_summary: {
      datasource: 'analytics',
      applied_filters: ['[RLS] orders.tenant_id = \'<redacted>\''],
      metric_definitions: { gmv: 'SUM(amount)' },
      compiled_sql: 'SELECT SUM(amount) FROM orders',
    },
  },
  llm_rows_shown: 1,
} as const;

const HAPPY_EVENTS: AgentRunEvent[] = [
  { event: 'run_started', run_id: 'run_1', trace_id: 'tr_agent_1', dry_run: false, model: 'test-llm' },
  { event: 'tool_call', turn: 1, call_id: 'c1', tool: 'search_semantic_assets', arguments: { query: 'gmv' } },
  searchResult,
  { event: 'tool_call', turn: 2, call_id: 'c2', tool: 'execute_semantic_query', arguments: { metrics: ['gmv'] } },
  governedExecution,
  { event: 'answer', text: 'GMV is 42 (query qry_1).', governance_status: 'verified', query_ids: ['qry_1'] },
  {
    event: 'run_finished',
    run_id: 'run_1',
    trace_id: 'tr_agent_1',
    status: 'completed',
    dry_run: false,
    turns: 3,
    tool_calls: [
      { turn: 1, tool: 'search_semantic_assets', status: 'success', error_code: null, duration_ms: 12, query_id: null },
      { turn: 2, tool: 'execute_semantic_query', status: 'success', error_code: null, duration_ms: 40, query_id: 'qry_1' },
    ],
    answer: 'GMV is 42 (query qry_1).',
    governance_status: 'verified',
    query_ids: ['qry_1'],
    usage: { model: 'test-llm', prompt_tokens: 205, completion_tokens: 50, total_tokens: 255, llm_calls: 3, llm_ms: 900 },
    duration_ms: 1200,
    error: null,
  },
];

function requestUrl(input: RequestInfo | URL): string {
  if (typeof input === 'string') return input;
  if (input instanceof URL) return input.href;
  return input.url;
}

function stubFetch(handler: (url: string, init?: RequestInit) => Response | Promise<Response> | undefined) {
  const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const url = requestUrl(input);
    if (url.endsWith('/api/v1/auth/me')) return jsonResponse(makeCaller());
    const matched = handler(url, init);
    if (matched) return matched;
    throw new Error(`Unhandled fetch: ${url}`);
  });
  return fetchMock;
}

type FetchCall = Parameters<typeof fetch>;

function findAskCall(fetchMock: ReturnType<typeof stubFetch>): FetchCall | undefined {
  return fetchMock.mock.calls.find(([input]) => requestUrl(input).endsWith('/api/v1/agent/ask'));
}

async function askQuestion(user: ReturnType<typeof userEvent.setup>, question = 'What is total GMV?') {
  await screen.findByTestId('agent-ask-submit');
  await user.type(screen.getByTestId('agent-ask-question'), question);
  await user.click(screen.getByTestId('agent-ask-submit'));
}

describe('Ask the Agent page', () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem('sl_locale', 'en-US');
    sessionStorage.setItem('sl_bearer_token', 'test-jwt');
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('is reached from the sidebar and is no longer a mode of the Sandbox', async () => {
    const user = userEvent.setup();
    stubFetch(() => undefined);
    renderApp(['/playground']);

    await screen.findByTestId('playground-mode-governed');
    expect(screen.getByTestId('playground-mode-exploratory')).toBeInTheDocument();
    expect(screen.queryByTestId('playground-mode-ask')).toBeNull();

    const link = within(screen.getByRole('navigation', { name: 'Primary' })).getByRole('link', {
      name: /Ask the Agent/i,
    });
    expect(link).toHaveAttribute('href', '/agent');
    await user.click(link);

    expect(await screen.findByTestId('agent-ask-panel')).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 1, name: 'Ask the Agent' })).toBeInTheDocument();
  });

  it('streams run events into a live trace, then renders the answer, governance banner, summary and result table', async () => {
    const user = userEvent.setup();
    const fetchMock = stubFetch(() => sseResponse(HAPPY_EVENTS));
    renderApp(['/agent']);

    await screen.findByTestId('agent-ask-submit');
    expect(screen.getByTestId('agent-ask-trace')).toHaveTextContent('Submit a question');
    expect(screen.getByTestId('agent-ask-submit')).toBeDisabled();
    await askQuestion(user);

    const askCall = findAskCall(fetchMock);
    expect(askCall).toBeDefined();
    const headers = new Headers(askCall?.[1]?.headers);
    expect(headers.get('Accept')).toBe('text/event-stream');
    expect(headers.get('Authorization')).toBe('Bearer test-jwt');
    expect(JSON.parse(String(askCall?.[1]?.body))).toEqual({ question: 'What is total GMV?', dry_run: false, domain: null });

    await waitFor(() => expect(screen.getByTestId('agent-ask-status')).toHaveTextContent('Completed'));

    const rows = screen.getAllByTestId('agent-ask-trace-row');
    expect(rows.map((row) => row.getAttribute('data-tool'))).toEqual(['search_semantic_assets', 'execute_semantic_query']);
    expect(rows.every((row) => row.getAttribute('data-status') === 'success')).toBe(true);
    expect(within(rows[0]).getByTestId('agent-ask-trace-args')).toHaveTextContent('"query":"gmv"');

    expect(screen.getByTestId('agent-ask-answer-text')).toHaveTextContent('GMV is 42 (query qry_1).');
    expect(screen.getByTestId('agent-ask-governance')).toHaveTextContent('Verified');

    const summary = screen.getByTestId('agent-ask-summary');
    expect(summary).toHaveTextContent('3');
    expect(summary).toHaveTextContent('255');
    expect(summary).toHaveTextContent('run_id: run_1');

    const result = screen.getByTestId('query-result-panel');
    expect(result).toHaveTextContent('qry_1');
    expect(result).toHaveTextContent('42');
    expect(result).toHaveTextContent('SELECT SUM(amount) FROM orders');

    expect(screen.queryByTestId('agent-ask-running')).toBeNull();
    expect(screen.queryByTestId('agent-ask-error')).toBeNull();
  });

  it('sends dry_run=true and the domain hint when plan-only is checked', async () => {
    const user = userEvent.setup();
    const fetchMock = stubFetch(() =>
      sseResponse([
        HAPPY_EVENTS[0],
        { event: 'answer', text: 'Plan: SUM(amount) grouped by status.', governance_status: 'none', query_ids: [] },
        {
          ...(HAPPY_EVENTS[HAPPY_EVENTS.length - 1] as Extract<AgentRunEvent, { event: 'run_finished' }>),
          dry_run: true,
          turns: 2,
          governance_status: 'none',
          tool_calls: [],
          query_ids: [],
        },
      ]),
    );
    renderApp(['/agent']);
    await screen.findByTestId('agent-ask-submit');

    await user.type(screen.getByTestId('agent-ask-question'), 'Plan GMV');
    await user.type(screen.getByTestId('agent-ask-domain'), 'sales');
    await user.click(screen.getByTestId('agent-ask-plan-only'));
    await user.click(screen.getByTestId('agent-ask-submit'));

    await waitFor(() => expect(screen.getByTestId('agent-ask-status')).toHaveTextContent('Completed'));
    const askCall = findAskCall(fetchMock);
    expect(JSON.parse(String(askCall?.[1]?.body))).toEqual({ question: 'Plan GMV', dry_run: true, domain: 'sales' });
    expect(screen.queryByTestId('agent-ask-governance')).toBeNull();
    expect(screen.queryByTestId('query-result-panel')).toBeNull();
  });

  it('flags exploratory runs as UNVERIFIED and renders the exploratory result panel', async () => {
    const user = userEvent.setup();
    stubFetch(() =>
      sseResponse([
        HAPPY_EVENTS[0],
        { event: 'tool_call', turn: 1, call_id: 'c9', tool: 'execute_exploratory_query', arguments: { domain: 'sales', root_entity: 'orders' } },
        {
          event: 'tool_result',
          turn: 1,
          call_id: 'c9',
          tool: 'execute_exploratory_query',
          status: 'success',
          duration_ms: 30,
          error_code: null,
          result: {
            query_id: 'qry_exp',
            trace_id: 'tr_agent_1',
            query_type: 'exploratory',
            governance_status: 'unverified',
            warning: 'This result uses ad hoc aggregations, not governed metrics.',
            dry_run: false,
            normalized_query: { root_entity: 'orders', aggregations: [], dimensions: [], time_dimension: null, filters: [], having: [], order_by: [] },
            columns: [{ name: 'n', type: 'integer', role: 'aggregation' }],
            rows: [{ n: 7 }],
            row_count: 1,
            is_truncated: false,
            truncation_reason: null,
            execution_time_ms: 30,
            lineage_summary: {
              datasource: 'analytics',
              applied_filters: [],
              metric_definitions: {},
              compiled_sql: 'SELECT COUNT(*) FROM orders',
              root_entity: 'orders',
              join_paths: [],
              mandatory_filter_policies: ['exclude_test_orders'],
              caveats: [],
            },
          },
          llm_rows_shown: 1,
        },
        { event: 'answer', text: 'There are 7 orders (UNVERIFIED).', governance_status: 'unverified', query_ids: ['qry_exp'] },
        {
          ...(HAPPY_EVENTS[HAPPY_EVENTS.length - 1] as Extract<AgentRunEvent, { event: 'run_finished' }>),
          governance_status: 'unverified',
          query_ids: ['qry_exp'],
        },
      ]),
    );
    renderApp(['/agent']);

    await askQuestion(user, 'How many orders?');

    await waitFor(() => expect(screen.getByTestId('agent-ask-status')).toHaveTextContent('Completed'));
    expect(screen.getByTestId('agent-ask-governance')).toHaveTextContent('Unverified');
    expect(screen.getByTestId('exploratory-result-panel')).toHaveTextContent('qry_exp');
    expect(screen.queryByTestId('query-result-panel')).toBeNull();
  });

  it('shows self-healing tool errors inline in the trace', async () => {
    const user = userEvent.setup();
    stubFetch(() =>
      sseResponse([
        HAPPY_EVENTS[0],
        { event: 'tool_call', turn: 1, call_id: 'c3', tool: 'execute_semantic_query', arguments: { metrics: ['gmv'] } },
        {
          event: 'tool_result',
          turn: 1,
          call_id: 'c3',
          tool: 'execute_semantic_query',
          status: 'error',
          duration_ms: 8,
          error_code: 'MISSING_PARTITION_FILTER',
          result: {
            error_code: 'MISSING_PARTITION_FILTER',
            http_status: 422,
            retryable_by_agent: true,
            message: 'A partition filter is required.',
            details: {},
            suggested_fix: 'Add time_dimension.date_range.',
            trace_id: 'tr_agent_1',
          },
          llm_rows_shown: null,
        },
        {
          ...(HAPPY_EVENTS[HAPPY_EVENTS.length - 1] as Extract<AgentRunEvent, { event: 'run_finished' }>),
          status: 'iteration_limit',
          turns: 10,
          governance_status: 'none',
          query_ids: [],
          error: {
            error_code: 'AGENT_ITERATION_LIMIT',
            http_status: 422,
            retryable_by_agent: true,
            message: 'Agent run exceeded the maximum of 10 LLM turns.',
            details: {},
            suggested_fix: 'Narrow the question or raise agent_max_turns.',
            trace_id: 'tr_agent_1',
          },
        },
      ]),
    );
    renderApp(['/agent']);

    await askQuestion(user);

    await waitFor(() => expect(screen.getByTestId('agent-ask-status')).toHaveTextContent('Turn limit reached'));
    const row = screen.getByTestId('agent-ask-trace-row');
    expect(row.getAttribute('data-status')).toBe('error');
    const traceError = within(row).getByTestId('agent-ask-trace-error');
    expect(traceError).toHaveTextContent('MISSING_PARTITION_FILTER');
    expect(traceError).toHaveTextContent('Add time_dimension.date_range.');
    const terminal = screen.getByTestId('agent-ask-terminal-error');
    expect(terminal).toHaveTextContent('AGENT_ITERATION_LIMIT');
    expect(terminal).toHaveTextContent('Narrow the question');
    expect(screen.getByTestId('agent-ask-answer-text')).toHaveTextContent('did not produce a text answer');
  });

  it('renders a friendly message when the agent is not configured', async () => {
    const user = userEvent.setup();
    stubFetch(() =>
      jsonResponse(
        {
          error_code: 'AGENT_NOT_CONFIGURED',
          http_status: 503,
          retryable_by_agent: false,
          message: 'The built-in agent is not configured.',
          details: {},
          suggested_fix: 'Set llm_base_url and llm_model in System Settings.',
          trace_id: 'tr_agent_1',
        },
        503,
        { 'X-Trace-Id': 'tr_agent_1' },
      ),
    );
    renderApp(['/agent']);

    await askQuestion(user);

    const error = await screen.findByTestId('agent-ask-error');
    expect(error).toHaveTextContent('AGENT_NOT_CONFIGURED');
    expect(error).toHaveTextContent('not configured');
    expect(screen.queryByTestId('agent-ask-summary')).toBeNull();
    expect(screen.getByTestId('agent-ask-submit')).toBeEnabled();
  });

  it('surfaces rate limiting with Retry-After guidance', async () => {
    const user = userEvent.setup();
    stubFetch(() =>
      jsonResponse(
        {
          error_code: 'RATE_LIMITED',
          http_status: 429,
          retryable_by_agent: true,
          message: 'Agent run rate limit exceeded.',
          details: { retry_after_sec: 12.5 },
          suggested_fix: 'Wait 12.5s before asking again.',
          trace_id: 'tr_agent_1',
        },
        429,
      ),
    );
    renderApp(['/agent']);

    await askQuestion(user);

    const error = await screen.findByTestId('agent-ask-error');
    expect(error).toHaveTextContent('RATE_LIMITED');
    expect(error).toHaveTextContent('Wait 12.5s before asking again.');
  });
});
