import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../App';
import type {
  AgentConversationDetail,
  AgentConversationSummary,
  AgentRunEvent,
  AgentTurn,
  AgentTurnToolCall,
} from '../lib/agentApi';
import type { CallerIdentity } from '../lib/api';
import { AuthProvider } from '../lib/auth';
import { I18nProvider } from '../lib/i18n';
import { ThemeProvider } from '../lib/theme';

// The ECharts chunk paints to a canvas, which jsdom lacks; the page tests record the option it would receive.
const chartOptions = vi.hoisted(() => [] as Array<Record<string, unknown>>);
vi.mock('../components/agent/EChartsBlock', () => ({
  default: ({ option }: { option: Record<string, unknown> }) => {
    chartOptions.push(option);
    return null;
  },
}));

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

function requestUrl(input: RequestInfo | URL): string {
  if (typeof input === 'string') return input;
  if (input instanceof URL) return input.href;
  return input.url;
}

// ------------------------------------------------------------------ run scripts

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

function runFinished(overrides: Partial<Extract<AgentRunEvent, { event: 'run_finished' }>> = {}): AgentRunEvent {
  return {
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
    conversation_id: 'conv-1',
    conversation_seq: 1,
    ...overrides,
  };
}

/** A governed two-tool run saved as turn `seq` of `conversationId`. */
function happyRun(conversationId = 'conv-1', seq = 1): AgentRunEvent[] {
  return [
    { event: 'run_started', run_id: 'run_1', trace_id: 'tr_agent_1', dry_run: false, model: 'test-llm' },
    { event: 'tool_call', turn: 1, call_id: 'c1', tool: 'search_semantic_assets', arguments: { query: 'gmv' } },
    searchResult,
    { event: 'tool_call', turn: 2, call_id: 'c2', tool: 'execute_semantic_query', arguments: { metrics: ['gmv'] } },
    governedExecution,
    { event: 'answer', text: 'GMV is 42 (query qry_1).', governance_status: 'verified', query_ids: ['qry_1'] },
    runFinished({ conversation_id: conversationId, conversation_seq: seq }),
  ];
}

/** A governed result shaped like the demo warehouse: one categorical dimension, two metrics of very different scale. */
const regionExecution = {
  event: 'tool_result',
  turn: 2,
  call_id: 'c2',
  tool: 'execute_semantic_query',
  status: 'success',
  duration_ms: 4,
  error_code: null,
  result: {
    query_id: 'qry_region',
    trace_id: 'tr_agent_1',
    dry_run: false,
    columns: [
      { name: 'customers.region', type: 'string', role: 'dimension', non_additive: false },
      { name: 'total_revenue', type: 'decimal', role: 'metric', non_additive: false },
      { name: 'order_count', type: 'integer', role: 'metric', non_additive: false },
    ],
    rows: [
      { 'customers.region': 'NA', total_revenue: '2500.00', order_count: 1 },
      { 'customers.region': 'APAC', total_revenue: '2000.50', order_count: 2 },
      { 'customers.region': 'EMEA', total_revenue: '450.25', order_count: 1 },
    ],
    row_count: 3,
    is_truncated: false,
    truncation_reason: null,
    execution_time_ms: 4,
    lineage_summary: { datasource: 'warehouse_demo_pg', applied_filters: [], metric_definitions: {}, compiled_sql: 'SELECT 1' },
  },
  llm_rows_shown: 3,
} as const;

/** What the model writes back for the result above, Markdown table included. */
const revenueAnswer = [
  "Here's revenue broken down by customer region:",
  '',
  '| Customer region | Total Revenue (USD) | Order Count |',
  '|---|---|---|',
  '| NA | 2,500.00 | 1 |',
  '| APAC | 2,000.50 | 2 |',
  '| EMEA | 450.25 | 1 |',
  '',
  '**Details**',
  '- **Query ID:** `qry_region`',
  '',
  '**Caveats**',
  '- Totals are small.',
].join('\n');

function executionRun(
  execution: typeof regionExecution | typeof statusExecution,
  answer: string,
  queryId: string,
  conversationId = 'conv-1',
  seq = 1,
): AgentRunEvent[] {
  return [
    { event: 'run_started', run_id: 'run_1', trace_id: 'tr_agent_1', dry_run: false, model: 'test-llm' },
    { event: 'tool_call', turn: 1, call_id: 'c1', tool: 'search_semantic_assets', arguments: { query: 'revenue' } },
    searchResult,
    { event: 'tool_call', turn: 2, call_id: 'c2', tool: 'execute_semantic_query', arguments: { metrics: ['total_revenue'] } },
    execution,
    { event: 'answer', text: answer, governance_status: 'verified', query_ids: [queryId] },
    runFinished({
      conversation_id: conversationId,
      conversation_seq: seq,
      answer,
      query_ids: [queryId],
      tool_calls: [
        { turn: 1, tool: 'search_semantic_assets', status: 'success', error_code: null, duration_ms: 12, query_id: null },
        { turn: 2, tool: 'execute_semantic_query', status: 'success', error_code: null, duration_ms: 4, query_id: queryId },
      ],
    }),
  ];
}

/** One metric by status: a breakdown that can also be drawn as a pie. */
const statusExecution = {
  ...regionExecution,
  result: {
    ...regionExecution.result,
    query_id: 'qry_status',
    columns: [
      { name: 'status', type: 'string', role: 'dimension', non_additive: false },
      { name: 'order_count', type: 'integer', role: 'metric', non_additive: false },
    ],
    rows: [
      { status: 'PAID', order_count: 2 },
      { status: 'SHIPPED', order_count: 1 },
      { status: 'CANCELLED', order_count: 1 },
    ],
  },
  llm_rows_shown: 3,
} as const;

// ---------------------------------------------------------- conversation stubs

function makeConversation(id: string, title = ''): AgentConversationDetail {
  const now = new Date('2026-01-01T10:00:00Z').toISOString();
  return { id, title, created_at: now, updated_at: now, turn_count: 0, last_status: null, turns: [] };
}

function summaryOf(conversation: AgentConversationDetail): AgentConversationSummary {
  const { turns, ...summary } = conversation;
  return summary;
}

/** What the server stores for a finished run: the same tool calls with their results, no live events. */
function storedTurnFrom(events: AgentRunEvent[], question: string, seq: number): AgentTurn {
  const finished = events.find((event) => event.event === 'run_finished');
  const answer = events.find((event) => event.event === 'answer');
  const toolCalls: AgentTurnToolCall[] = [];
  for (const event of events) {
    if (event.event === 'tool_call') {
      const result = events.find(
        (candidate): candidate is Extract<AgentRunEvent, { event: 'tool_result' }> =>
          candidate.event === 'tool_result' && candidate.call_id === event.call_id,
      );
      toolCalls.push({
        turn: event.turn,
        tool: event.tool,
        status: result?.status ?? 'error',
        error_code: result?.error_code ?? null,
        duration_ms: result?.duration_ms ?? 0,
        query_id: typeof result?.result?.query_id === 'string' ? result.result.query_id : null,
        arguments: event.arguments,
        result: result?.result ?? null,
      });
    }
  }
  const terminal = finished && finished.event === 'run_finished' ? finished : null;
  return {
    id: `turn-${seq}`,
    seq,
    question,
    dry_run: false,
    domain: null,
    run_id: terminal?.run_id ?? 'run_1',
    trace_id: 'tr_agent_1',
    status: terminal?.status ?? 'completed',
    answer: answer && answer.event === 'answer' ? answer.text : null,
    governance_status: terminal?.governance_status ?? 'none',
    query_ids: terminal?.query_ids ?? [],
    tool_calls: toolCalls,
    usage: terminal?.usage ?? { model: null, prompt_tokens: 0, completion_tokens: 0, total_tokens: 0, llm_calls: 0, llm_ms: 0 },
    error: terminal?.error ?? null,
    duration_ms: terminal?.duration_ms ?? 0,
    created_at: new Date().toISOString(),
  };
}

interface StubOptions {
  /** One script of run events per ask, consumed in order. */
  asks: AgentRunEvent[][];
  conversations?: AgentConversationDetail[];
  /** Pre-flight error returned for every ask instead of streaming. */
  askError?: Response;
}

function stubAgentApi(options: StubOptions) {
  const conversations: AgentConversationDetail[] = (options.conversations ?? []).map((c) => ({ ...c, turns: [...c.turns] }));
  const calls: Array<{ url: string; method: string; init?: RequestInit }> = [];
  let askIndex = 0;
  const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
    const url = requestUrl(input);
    const method = init?.method ?? 'GET';
    calls.push({ url, method, init });
    if (url.endsWith('/api/v1/auth/me')) return jsonResponse(makeCaller());

    const conversationMatch = url.match(/\/api\/v1\/agent\/conversations(?:\/([^?]+))?/);
    if (conversationMatch) {
      const id = conversationMatch[1];
      if (method === 'POST' && !id) {
        const created = makeConversation(`conv-${conversations.length + 1}`);
        conversations.unshift(created);
        return jsonResponse(created, 201);
      }
      if (method === 'DELETE' && id) {
        const index = conversations.findIndex((c) => c.id === id);
        if (index === -1) return jsonResponse({ error_code: 'CONVERSATION_NOT_FOUND', http_status: 404, retryable_by_agent: false, message: 'Conversation not found.', details: {}, suggested_fix: '', trace_id: 'tr' }, 404);
        conversations.splice(index, 1);
        return new Response(null, { status: 204, headers: { 'X-Trace-Id': 'tr' } });
      }
      if (method === 'GET' && !id) {
        return jsonResponse({ items: conversations.map(summaryOf), total: conversations.length, limit: 50, offset: 0 });
      }
      if (method === 'GET' && id) {
        const found = conversations.find((c) => c.id === id);
        return found ? jsonResponse(found) : jsonResponse({ error_code: 'CONVERSATION_NOT_FOUND', http_status: 404, retryable_by_agent: false, message: 'Conversation not found.', details: { conversation_id: id }, suggested_fix: '', trace_id: 'tr' }, 404);
      }
    }

    if (url.endsWith('/api/v1/agent/ask')) {
      if (options.askError) return options.askError;
      const script = options.asks[askIndex++];
      if (!script) throw new Error('ask script exhausted');
      const body = JSON.parse(String(init?.body)) as { question: string; conversation_id: string | null };
      const terminal = script.find((event) => event.event === 'run_finished');
      // The server persists before it emits run_finished, so the saved turn is there on refetch.
      if (terminal && terminal.event === 'run_finished' && terminal.conversation_seq !== null) {
        const conversation = conversations.find((c) => c.id === terminal.conversation_id);
        if (conversation) {
          conversation.turns.push(storedTurnFrom(script, body.question, terminal.conversation_seq));
          conversation.turn_count = conversation.turns.length;
          conversation.last_status = terminal.status;
          if (!conversation.title) conversation.title = body.question.slice(0, 60);
        }
      }
      return sseResponse(script);
    }

    throw new Error(`Unhandled fetch: ${method} ${url}`);
  });
  return {
    calls,
    conversations,
    fetchMock,
    asks: () => calls.filter((call) => call.url.endsWith('/api/v1/agent/ask')),
    creates: () => calls.filter((call) => call.method === 'POST' && call.url.endsWith('/api/v1/agent/conversations')),
    deletes: () => calls.filter((call) => call.method === 'DELETE'),
  };
}

type User = ReturnType<typeof userEvent.setup>;

async function askQuestion(user: User, question = 'What is total GMV?') {
  await user.type(screen.getByTestId('agent-ask-question'), question);
  await user.click(screen.getByTestId('agent-ask-submit'));
}

function bodyOf(call: { init?: RequestInit } | undefined) {
  return JSON.parse(String(call?.init?.body));
}

const CONVERSATION_PATH = /^\/api\/v1\/agent\/conversations/;

describe('Ask the Agent page', () => {
  beforeEach(() => {
    localStorage.clear();
    sessionStorage.clear();
    localStorage.setItem('sl_locale', 'en-US');
    sessionStorage.setItem('sl_bearer_token', 'test-jwt');
    chartOptions.length = 0;
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('is reached from the sidebar and is no longer a mode of the Sandbox', async () => {
    const user = userEvent.setup();
    stubAgentApi({ asks: [] });
    renderApp(['/playground']);

    await screen.findByTestId('playground-mode-governed');
    expect(screen.getByTestId('playground-mode-exploratory')).toBeInTheDocument();
    expect(screen.queryByTestId('playground-mode-ask')).toBeNull();

    const link = within(screen.getByRole('navigation', { name: 'Primary' })).getByRole('link', {
      name: /Ask the Agent/i,
    });
    expect(link).toHaveAttribute('href', '/agent');
    await user.click(link);

    expect(await screen.findByTestId('agent-thread-empty')).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 1, name: 'Ask the Agent' })).toBeInTheDocument();
  });

  it('creates a conversation on the first question, streams the run, and shows the saved turn exactly once', async () => {
    const user = userEvent.setup();
    const stub = stubAgentApi({ asks: [happyRun()] });
    renderApp(['/agent']);
    await screen.findByTestId('agent-conversation-list-empty');
    expect(screen.getByTestId('agent-ask-submit')).toBeDisabled();

    await askQuestion(user);

    const askCall = stub.asks()[0];
    expect(askCall).toBeDefined();
    const headers = new Headers(askCall?.init?.headers);
    expect(headers.get('Accept')).toBe('text/event-stream');
    expect(headers.get('Authorization')).toBe('Bearer test-jwt');
    expect(bodyOf(askCall)).toEqual({ question: 'What is total GMV?', dry_run: false, domain: null, conversation_id: 'conv-1' });
    // The conversation exists before the run is asked to join it.
    expect(stub.creates()).toHaveLength(1);
    expect(stub.calls.indexOf(stub.creates()[0])).toBeLessThan(stub.calls.indexOf(askCall!));

    await waitFor(() => expect(screen.getByTestId('agent-ask-status')).toHaveTextContent('Completed'));
    // The live copy yields to the refetched saved copy: never two cards for one turn.
    await waitFor(() => expect(screen.getAllByTestId('agent-turn')).toHaveLength(1));
    expect(screen.getByTestId('agent-turn-question')).toHaveTextContent('What is total GMV?');
    expect(screen.getByTestId('agent-ask-answer-text')).toHaveTextContent('GMV is 42 (query qry_1).');
    expect(screen.getByTestId('agent-ask-governance')).toHaveTextContent('Verified');
    expect(screen.queryByTestId('agent-ask-running')).toBeNull();
    expect(screen.queryByTestId('agent-turn-not-saved')).toBeNull();
    // A lone metric has no axis to draw against, so the turn gets no chart.
    expect(screen.queryByTestId('agent-chart')).toBeNull();
    expect(screen.queryByTestId('agent-turn-copy')).toBeInTheDocument();

    expect(await screen.findAllByTestId('agent-conversation-item')).toHaveLength(1);
    expect(screen.getByTestId('agent-conversation-item')).toHaveTextContent('What is total GMV?');
    expect(screen.getByTestId('agent-conversation-item')).toHaveTextContent('1 turns');
    expect(screen.getByTestId('agent-conversation-item')).toHaveAttribute('data-active', 'true');

    // Details collapse once the run completes; expanding shows the trace, summary and result table.
    expect(screen.queryByTestId('agent-ask-summary')).toBeNull();
    await user.click(screen.getByTestId('agent-turn-details-toggle'));
    const rows = screen.getAllByTestId('agent-ask-trace-row');
    expect(rows.map((row) => row.getAttribute('data-tool'))).toEqual(['search_semantic_assets', 'execute_semantic_query']);
    expect(within(rows[0]).getByTestId('agent-ask-trace-args')).toHaveTextContent('"query":"gmv"');
    expect(screen.getByTestId('agent-ask-summary')).toHaveTextContent('255');
    const result = screen.getByTestId('query-result-panel');
    expect(result).toHaveTextContent('qry_1');
    expect(result).toHaveTextContent('SELECT SUM(amount) FROM orders');
    expect(screen.queryByTestId('agent-ask-error')).toBeNull();
  });

  it('sends follow-ups into the same conversation without creating another', async () => {
    const user = userEvent.setup();
    const stub = stubAgentApi({ asks: [happyRun(), happyRun('conv-1', 2)] });
    renderApp(['/agent']);
    await screen.findByTestId('agent-conversation-list-empty');

    await askQuestion(user, 'What is total GMV?');
    await waitFor(() => expect(screen.getAllByTestId('agent-turn')).toHaveLength(1));
    await waitFor(() => expect(screen.queryByTestId('agent-ask-stop')).toBeNull());

    await askQuestion(user, 'Now by region');
    await waitFor(() => expect(screen.getAllByTestId('agent-turn')).toHaveLength(2));

    expect(stub.creates()).toHaveLength(1);
    expect(bodyOf(stub.asks()[1])).toEqual({ question: 'Now by region', dry_run: false, domain: null, conversation_id: 'conv-1' });
    expect(screen.getAllByTestId('agent-turn-question').map((node) => node.textContent)).toEqual([
      expect.stringContaining('What is total GMV?'),
      expect.stringContaining('Now by region'),
    ]);
    expect(screen.getByTestId('agent-conversation-item')).toHaveTextContent('2 turns');
  });

  it('renders the answer as Markdown and charts the executed result above it', async () => {
    const user = userEvent.setup();
    stubAgentApi({ asks: [executionRun(regionExecution, revenueAnswer, 'qry_region')] });
    renderApp(['/agent']);
    await screen.findByTestId('agent-conversation-list-empty');

    await askQuestion(user, 'What is revenue by customer region?');
    await waitFor(() => expect(screen.getAllByTestId('agent-turn')).toHaveLength(1));

    // The pipe table the model wrote is a real table.
    const answer = screen.getByTestId('agent-ask-answer-text');
    const table = within(answer).getByRole('table');
    expect(within(table).getAllByRole('columnheader').map((cell) => cell.textContent)).toEqual([
      'Customer region',
      'Total Revenue (USD)',
      'Order Count',
    ]);
    expect(within(table).getAllByRole('row')).toHaveLength(4);
    expect(within(answer).getAllByRole('strong').map((node) => node.textContent)).toEqual(['Details', 'Query ID:', 'Caveats']);
    expect(within(answer).getByText('qry_region').tagName).toBe('CODE');

    // The chart is drawn from the tool result, not the prose, and sits above the answer.
    const chart = screen.getByTestId('agent-chart');
    expect(chart).toHaveAttribute('data-chart-kind', 'bar');
    expect(chart.compareDocumentPosition(answer) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    const option = chartOptions.at(-1)!;
    const series = option.series as Array<{ name: string; type: string; data: unknown[] }>;
    expect(series.map((entry) => [entry.name, entry.type, entry.data])).toEqual([
      ['total_revenue', 'bar', [2500, 2000.5, 450.25]],
      ['order_count', 'bar', [1, 2, 1]],
    ]);
    expect((option.xAxis as { data: string[] }).data).toEqual(['NA', 'APAC', 'EMEA']);
    // Order count is a thousand times smaller than revenue, so it starts toggled off; the legend brings it back.
    expect((option.legend as { selected: Record<string, boolean> }).selected).toEqual({ order_count: false });
    // Two metrics share no pie, and without a time dimension there is no line.
    expect(screen.getByTestId('agent-chart-kind-bar')).toHaveAttribute('aria-pressed', 'true');
    expect(screen.queryByTestId('agent-chart-kind-pie')).toBeNull();
    expect(screen.queryByTestId('agent-chart-kind-line')).toBeNull();
  });

  it('charts a stored conversation on open and switches to a pie on request', async () => {
    const user = userEvent.setup();
    const stored = makeConversation('conv-7', 'Order count by status');
    stored.turns.push(storedTurnFrom(executionRun(statusExecution, 'Orders by status.', 'qry_status', 'conv-7', 1), 'Order count by status', 1));
    stored.turn_count = 1;
    stored.last_status = 'completed';
    stubAgentApi({ asks: [], conversations: [stored] });
    renderApp(['/agent']);

    const item = await screen.findByTestId('agent-conversation-item');
    await user.click(within(item).getByTestId('agent-conversation-select'));

    const chart = await screen.findByTestId('agent-chart');
    expect(chart).toHaveAttribute('data-chart-kind', 'bar');
    expect(screen.getByTestId('agent-chart-kind-bar')).toBeInTheDocument();
    expect(screen.getByTestId('agent-chart-kind-pie')).toBeInTheDocument();
    expect(screen.queryByTestId('agent-chart-kind-line')).toBeNull();

    await user.click(screen.getByTestId('agent-chart-kind-pie'));
    expect(chart).toHaveAttribute('data-chart-kind', 'pie');
    const pie = (chartOptions.at(-1)!.series as Array<{ type: string; data: Array<{ name: string; value: number }> }>)[0];
    expect(pie.type).toBe('pie');
    expect(pie.data).toEqual([
      { name: 'PAID', value: 2 },
      { name: 'SHIPPED', value: 1 },
      { name: 'CANCELLED', value: 1 },
    ]);
  });

  it('copies the answer as Markdown source', async () => {
    const user = userEvent.setup();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true });
    stubAgentApi({ asks: [executionRun(regionExecution, revenueAnswer, 'qry_region')] });
    renderApp(['/agent']);
    await screen.findByTestId('agent-conversation-list-empty');

    await askQuestion(user, 'What is revenue by customer region?');
    await waitFor(() => expect(screen.getAllByTestId('agent-turn')).toHaveLength(1));

    await user.click(screen.getByTestId('agent-turn-copy'));
    // The table and the emphasis go out as Markdown, not as rendered text.
    expect(writeText).toHaveBeenCalledWith(revenueAnswer);
    expect(await screen.findByTitle('Copied')).toBeInTheDocument();
  });

  it('sends dry_run=true and the domain hint when plan-only is checked', async () => {
    const user = userEvent.setup();
    const stub = stubAgentApi({
      asks: [
        [
          { event: 'run_started', run_id: 'run_1', trace_id: 'tr_agent_1', dry_run: true, model: 'test-llm' },
          { event: 'answer', text: 'Plan: SUM(amount) grouped by status.', governance_status: 'none', query_ids: [] },
          runFinished({ dry_run: true, turns: 2, governance_status: 'none', tool_calls: [], query_ids: [] }),
        ],
      ],
    });
    renderApp(['/agent']);
    await screen.findByTestId('agent-conversation-list-empty');

    await user.type(screen.getByTestId('agent-ask-question'), 'Plan GMV');
    await user.type(screen.getByTestId('agent-ask-domain'), 'sales');
    await user.click(screen.getByTestId('agent-ask-plan-only'));
    await user.click(screen.getByTestId('agent-ask-submit'));

    await waitFor(() => expect(screen.getByTestId('agent-ask-status')).toHaveTextContent('Completed'));
    expect(bodyOf(stub.asks()[0])).toEqual({ question: 'Plan GMV', dry_run: true, domain: 'sales', conversation_id: 'conv-1' });
    expect(screen.queryByTestId('agent-ask-governance')).toBeNull();
    await user.click(screen.getByTestId('agent-turn-details-toggle'));
    expect(screen.queryByTestId('query-result-panel')).toBeNull();
  });

  it('flags exploratory runs as UNVERIFIED and renders the exploratory result panel', async () => {
    const user = userEvent.setup();
    stubAgentApi({
      asks: [
        [
          { event: 'run_started', run_id: 'run_1', trace_id: 'tr_agent_1', dry_run: false, model: 'test-llm' },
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
          runFinished({ governance_status: 'unverified', query_ids: ['qry_exp'] }),
        ],
      ],
    });
    renderApp(['/agent']);
    await screen.findByTestId('agent-conversation-list-empty');

    await askQuestion(user, 'How many orders?');

    await waitFor(() => expect(screen.getByTestId('agent-ask-status')).toHaveTextContent('Completed'));
    expect(screen.getByTestId('agent-ask-governance')).toHaveTextContent('Unverified');
    await user.click(screen.getByTestId('agent-turn-details-toggle'));
    expect(await screen.findByTestId('exploratory-result-panel')).toHaveTextContent('qry_exp');
    expect(screen.queryByTestId('query-result-panel')).toBeNull();
  });

  it('shows self-healing tool errors inline in the trace', async () => {
    const user = userEvent.setup();
    stubAgentApi({
      asks: [
        [
          { event: 'run_started', run_id: 'run_1', trace_id: 'tr_agent_1', dry_run: false, model: 'test-llm' },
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
          runFinished({
            status: 'iteration_limit',
            turns: 10,
            governance_status: 'none',
            query_ids: [],
            answer: null,
            tool_calls: [{ turn: 1, tool: 'execute_semantic_query', status: 'error', error_code: 'MISSING_PARTITION_FILTER', duration_ms: 8, query_id: null }],
            error: {
              error_code: 'AGENT_ITERATION_LIMIT',
              http_status: 422,
              retryable_by_agent: true,
              message: 'Agent run exceeded the maximum of 10 LLM turns.',
              details: {},
              suggested_fix: 'Narrow the question or raise agent_max_turns.',
              trace_id: 'tr_agent_1',
            },
          }),
        ],
      ],
    });
    renderApp(['/agent']);
    await screen.findByTestId('agent-conversation-list-empty');

    await askQuestion(user);

    await waitFor(() => expect(screen.getByTestId('agent-ask-status')).toHaveTextContent('Turn limit reached'));
    const turn = screen.getByTestId('agent-turn');
    expect(turn).toHaveAttribute('data-status', 'iteration_limit');
    expect(screen.getByTestId('agent-ask-answer-text')).toHaveTextContent('did not produce a text answer');
    await user.click(screen.getByTestId('agent-turn-details-toggle'));
    const row = screen.getByTestId('agent-ask-trace-row');
    expect(row.getAttribute('data-status')).toBe('error');
    const traceError = within(row).getByTestId('agent-ask-trace-error');
    expect(traceError).toHaveTextContent('MISSING_PARTITION_FILTER');
    expect(traceError).toHaveTextContent('Add time_dimension.date_range.');
    const terminal = screen.getByTestId('agent-ask-terminal-error');
    expect(terminal).toHaveTextContent('AGENT_ITERATION_LIMIT');
    expect(terminal).toHaveTextContent('Narrow the question');
    // A failed turn is still a saved turn.
    await waitFor(() => expect(screen.getAllByTestId('agent-turn')).toHaveLength(1));
  });

  it('opens a stored conversation with its saved results and offers Run again', async () => {
    const user = userEvent.setup();
    const stored = makeConversation('conv-7', 'GMV by status');
    stored.turns.push({
      id: 'turn-1',
      seq: 1,
      question: 'GMV by status',
      dry_run: false,
      domain: 'sales',
      run_id: 'run_old',
      trace_id: 'tr_old',
      status: 'completed',
      answer: 'GMV by status: paid 10 (query qry_old).',
      governance_status: 'verified',
      query_ids: ['qry_old'],
      tool_calls: [
        {
          turn: 1,
          tool: 'execute_semantic_query',
          status: 'success',
          error_code: null,
          duration_ms: 11,
          query_id: 'qry_old',
          arguments: { metrics: ['gmv'], dimensions: ['status'] },
          result: {
            query_id: 'qry_old',
            trace_id: 'tr_old',
            dry_run: false,
            columns: [
              { name: 'status', type: 'string', role: 'dimension' },
              { name: 'gmv', type: 'decimal', role: 'metric' },
            ],
            rows: [{ status: 'paid', gmv: 10 }],
            row_count: 1,
            is_truncated: false,
            truncation_reason: null,
            execution_time_ms: 11,
            lineage_summary: { datasource: 'analytics', applied_filters: [], metric_definitions: {}, compiled_sql: 'SELECT status, SUM(amount) FROM orders GROUP BY 1' },
          },
        },
      ],
      usage: { model: 'test-llm', prompt_tokens: 100, completion_tokens: 20, total_tokens: 120, llm_calls: 2, llm_ms: 400 },
      error: null,
      duration_ms: 500,
      created_at: new Date().toISOString(),
    });
    stored.turn_count = 1;
    stored.last_status = 'completed';
    const stub = stubAgentApi({ asks: [happyRun('conv-7', 2)], conversations: [stored] });
    renderApp(['/agent']);

    const item = await screen.findByTestId('agent-conversation-item');
    expect(item).toHaveTextContent('GMV by status');
    expect(screen.queryByTestId('agent-turn')).toBeNull(); // the list never loads turn payloads

    await user.click(within(item).getByTestId('agent-conversation-select'));
    const question = await screen.findByTestId('agent-turn-question');
    expect(question).toHaveTextContent('GMV by status');
    expect(screen.getByTestId('agent-ask-answer-text')).toHaveTextContent('GMV by status: paid 10 (query qry_old).');
    expect(stub.asks()).toHaveLength(0);
    await user.click(screen.getByTestId('agent-turn-details-toggle'));
    const result = screen.getByTestId('query-result-panel');
    expect(result).toHaveTextContent('paid');
    expect(result).toHaveTextContent('SELECT status, SUM(amount) FROM orders GROUP BY 1');
    const row = screen.getByTestId('agent-ask-trace-row');
    expect(row.getAttribute('data-tool')).toBe('execute_semantic_query');
    expect(within(row).getByTestId('agent-ask-trace-args')).toHaveTextContent('"dimensions":["status"]');

    await user.click(screen.getByTestId('agent-turn-run-again'));
    expect(screen.getByTestId('agent-ask-question')).toHaveValue('GMV by status');
  });

  it('follows up inside a stored conversation', async () => {
    const user = userEvent.setup();
    const stored = makeConversation('conv-7', 'GMV by status');
    stored.turns.push(storedTurnFrom(happyRun('conv-7', 1), 'GMV by status', 1));
    stored.turn_count = 1;
    stored.last_status = 'completed';
    const stub = stubAgentApi({ asks: [happyRun('conv-7', 2)], conversations: [stored] });
    renderApp(['/agent']);

    await user.click(within(await screen.findByTestId('agent-conversation-item')).getByTestId('agent-conversation-select'));
    await screen.findByTestId('agent-turn-question');
    await askQuestion(user, 'Now by region');

    await waitFor(() => expect(screen.getAllByTestId('agent-turn')).toHaveLength(2));
    expect(stub.creates()).toHaveLength(0);
    expect(bodyOf(stub.asks()[0])).toEqual({ question: 'Now by region', dry_run: false, domain: null, conversation_id: 'conv-7' });
    expect(screen.getByTestId('agent-conversation-item')).toHaveTextContent('2 turns');
  });

  it('deletes a conversation after an inline confirmation and resets the thread', async () => {
    const user = userEvent.setup();
    const stored = makeConversation('conv-7', 'Old thread');
    stored.turn_count = 3;
    const stub = stubAgentApi({ asks: [], conversations: [stored] });
    renderApp(['/agent']);
    await user.click(await screen.findByTestId('agent-conversation-item'));

    await user.click(screen.getByTestId('agent-delete-conversation'));
    expect(stub.deletes()).toHaveLength(0); // nothing is sent before confirming
    expect(screen.getByTestId('agent-delete-confirm')).toHaveTextContent('Delete "Old thread"?');
    await user.click(screen.getByTestId('agent-delete-confirm-no'));
    expect(screen.queryByTestId('agent-delete-confirm')).toBeNull();

    await user.click(screen.getByTestId('agent-delete-conversation'));
    await user.click(screen.getByTestId('agent-delete-confirm-yes'));

    await waitFor(() => expect(stub.deletes()).toHaveLength(1));
    expect(stub.deletes()[0].url).toBe('/api/v1/agent/conversations/conv-7');
    await screen.findByTestId('agent-conversation-list-empty');
    expect(screen.getByTestId('agent-thread-empty')).toBeInTheDocument();
  });

  it('keeps an unsaved turn visible with a notice when the server could not save it', async () => {
    const user = userEvent.setup();
    stubAgentApi({ asks: [happyRun('conv-1', 1).map((event) => (event.event === 'run_finished' ? runFinished({ conversation_seq: null }) : event))] });
    renderApp(['/agent']);
    await screen.findByTestId('agent-conversation-list-empty');

    await askQuestion(user);

    await waitFor(() => expect(screen.getByTestId('agent-ask-status')).toHaveTextContent('Completed'));
    expect(screen.getByTestId('agent-turn-not-saved')).toBeInTheDocument();
    expect(screen.getAllByTestId('agent-turn')).toHaveLength(1);
    expect(screen.getByTestId('agent-ask-answer-text')).toHaveTextContent('GMV is 42');
  });

  it('renders a friendly message when the agent is not configured and leaves no empty conversation behind', async () => {
    const user = userEvent.setup();
    const stub = stubAgentApi({
      asks: [],
      askError: jsonResponse(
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
    });
    renderApp(['/agent']);
    await screen.findByTestId('agent-conversation-list-empty');

    await askQuestion(user);

    const error = await screen.findByTestId('agent-ask-error');
    expect(error).toHaveTextContent('AGENT_NOT_CONFIGURED');
    expect(error).toHaveTextContent('not configured');
    expect(screen.queryByTestId('agent-ask-summary')).toBeNull();
    expect(screen.getByTestId('agent-ask-submit')).toBeInTheDocument();
    expect(screen.queryByTestId('agent-ask-stop')).toBeNull();
    // The run never started, so the conversation created for it is removed again.
    await waitFor(() => expect(stub.deletes()).toHaveLength(1));
    await waitFor(() => expect(screen.queryByTestId('agent-turn')).toBeNull());
    expect(screen.getByTestId('agent-thread-empty')).toBeInTheDocument();
  });

  it('surfaces rate limiting with Retry-After guidance', async () => {
    const user = userEvent.setup();
    stubAgentApi({
      asks: [],
      askError: jsonResponse(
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
    });
    renderApp(['/agent']);
    await screen.findByTestId('agent-conversation-list-empty');

    await askQuestion(user);

    const error = await screen.findByTestId('agent-ask-error');
    expect(error).toHaveTextContent('RATE_LIMITED');
    expect(error).toHaveTextContent('Wait 12.5s before asking again.');
  });

  it('starts over when the open conversation no longer exists', async () => {
    const user = userEvent.setup();
    const stale = makeConversation('conv-404', 'Vanishing');
    const stub = stubAgentApi({
      asks: [],
      conversations: [stale],
      askError: jsonResponse(
        {
          error_code: 'CONVERSATION_NOT_FOUND',
          http_status: 404,
          retryable_by_agent: false,
          message: 'Conversation not found.',
          details: { conversation_id: 'conv-404' },
          suggested_fix: 'List your conversations with GET /api/v1/agent/conversations.',
          trace_id: 'tr_agent_1',
        },
        404,
      ),
    });
    renderApp(['/agent']);
    await user.click(within(await screen.findByTestId('agent-conversation-item')).getByTestId('agent-conversation-select'));

    await askQuestion(user);

    const error = await screen.findByTestId('agent-ask-error');
    expect(error).toHaveTextContent('CONVERSATION_NOT_FOUND');
    expect(screen.getByTestId('agent-thread-empty')).toBeInTheDocument();
    // The stale conversation was selected, so nothing was created for this run and nothing is deleted.
    expect(stub.deletes()).toHaveLength(0);
  });

  it('stops a running turn on request', async () => {
    const user = userEvent.setup();
    let controller: ReadableStreamDefaultController<Uint8Array> | null = null;
    const stream = new ReadableStream<Uint8Array>({
      start(c) {
        controller = c;
        c.enqueue(new TextEncoder().encode(`data: ${JSON.stringify(happyRun()[0])}\n\n`));
      },
    });
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = requestUrl(input);
      if (url.endsWith('/api/v1/auth/me')) return jsonResponse(makeCaller());
      if (url.endsWith('/api/v1/agent/conversations') && init?.method === 'POST') {
        return jsonResponse(makeConversation('conv-1'), 201);
      }
      if (CONVERSATION_PATH.test(url)) {
        return jsonResponse({ items: [], total: 0, limit: 50, offset: 0 });
      }
      if (url.endsWith('/api/v1/agent/ask')) {
        // A real fetch rejects the body stream when its signal aborts; the stub must too.
        init?.signal?.addEventListener('abort', () => {
          controller?.error(new DOMException('The operation was aborted.', 'AbortError'));
        });
        return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream' } });
      }
      throw new Error(`Unhandled fetch: ${url}`);
    });
    renderApp(['/agent']);
    await screen.findByTestId('agent-conversation-list-empty');

    await askQuestion(user);
    expect(await screen.findByTestId('agent-ask-stop')).toBeInTheDocument();
    expect(screen.getByTestId('agent-ask-running')).toBeInTheDocument();
    expect(screen.queryByTestId('agent-ask-submit')).toBeNull();

    await user.click(screen.getByTestId('agent-ask-stop'));
    expect(controller).not.toBeNull();
    expect(fetchMock.mock.calls.some(([input, init]) => requestUrl(input).endsWith('/api/v1/agent/ask') && init?.signal?.aborted)).toBe(true);
    await waitFor(() => expect(screen.getByTestId('agent-ask-submit')).toBeInTheDocument());
    expect(screen.queryByTestId('agent-ask-stop')).toBeNull();
  });
});
