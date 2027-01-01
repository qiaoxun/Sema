import { useMutation, useQuery, type UseMutationOptions } from '@tanstack/react-query';
import {
  apiFetch,
  getStoredToken,
  normalizeApiError,
  notifyUnauthorized,
  setLastTraceId,
  type ExecuteExploratoryQueryResponse,
  type ExecuteSemanticQueryResponse,
  type GetModelDetailsResponse,
  type LookupDimensionValuesResponse,
  type SearchAssetsResponse,
} from './api';

export type AssetType = 'entity' | 'metric' | 'glossary' | 'verified_query';

export type TimeGranularity =
  | 'none'
  | 'raw'
  | 'hour'
  | 'day'
  | 'week'
  | 'month'
  | 'quarter'
  | 'year';

export type FilterOperator =
  | 'eq'
  | 'neq'
  | 'in'
  | 'not_in'
  | 'gt'
  | 'gte'
  | 'lt'
  | 'lte'
  | 'between'
  | 'like'
  | 'is_null'
  | 'is_not_null';

export type OrderDirection = 'asc' | 'desc';

export type UnsharedDimensionMode = 'reject' | 'null_pad' | 'broadcast';

export interface SearchAssetsInput {
  query: string;
  domain?: string | null;
  asset_types?: AssetType[] | null;
  top_k?: number;
}

export interface GetModelDetailsInput {
  entity_names?: string[] | null;
  metric_names?: string[] | null;
  domain?: string | null;
}

export interface LookupDimensionValuesInput {
  entity: string;
  dimension: string;
  keyword?: string;
  limit?: number;
  domain?: string | null;
}

export interface TimeDimensionDSL {
  name: string;
  granularity?: TimeGranularity;
  date_range?: [string, string] | null;
}

export interface FilterConditionDSL {
  field: string;
  operator: FilterOperator;
  value?: unknown;
  scope_entity?: string | null;
}

export interface OrderByDSL {
  field: string;
  direction: OrderDirection;
}

export interface SemanticQueryDSL {
  domain?: string | null;
  metrics: string[];
  dimensions?: string[];
  time_dimension?: TimeDimensionDSL | null;
  filters?: FilterConditionDSL[];
  join_hints?: Record<string, string>;
  unshared_dimension_mode?: UnsharedDimensionMode;
  order_by?: OrderByDSL[];
  limit?: number;
  dry_run?: boolean;
}

export type ExploratoryAggregationFunction =
  | 'count_rows'
  | 'count_non_null'
  | 'count_distinct'
  | 'sum'
  | 'avg'
  | 'min'
  | 'max';

export interface ExploratoryPurposeDSL {
  user_question: string;
  reason: string;
  considered_metrics: string[];
}

export interface ExploratoryAggregationDSL {
  function: ExploratoryAggregationFunction;
  field: string | null;
  alias: string;
  filters?: FilterConditionDSL[];
}

export interface ExploratoryQueryDSL {
  domain: string;
  root_entity: string;
  purpose: ExploratoryPurposeDSL;
  aggregations: ExploratoryAggregationDSL[];
  dimensions?: string[];
  time_dimension?: TimeDimensionDSL | null;
  filters?: FilterConditionDSL[];
  having?: FilterConditionDSL[];
  join_hints?: Record<string, string>;
  order_by?: OrderByDSL[];
  limit?: number;
  dry_run?: boolean;
}

export const agentKeys = {
  all: ['agent'] as const,
  search: (input: SearchAssetsInput) => ['agent', 'search', input] as const,
  details: (input: GetModelDetailsInput) => ['agent', 'details', input] as const,
  lookup: (input: LookupDimensionValuesInput) => ['agent', 'lookup', input] as const,
};

/**
 * Normalize a draft SemanticQueryDSL so strict backend validation (`extra="forbid"`)
 * receives clean optional fields without empty strings or partial date ranges.
 */
export function sanitizeSemanticQueryDsl(dsl: SemanticQueryDSL): SemanticQueryDSL {
  const sanitized: SemanticQueryDSL = {
    metrics: dsl.metrics.map((m) => m.trim()).filter(Boolean),
    dimensions: (dsl.dimensions ?? []).map((d) => d.trim()).filter(Boolean),
    filters: (dsl.filters ?? [])
      .filter((f) => f.field.trim().length > 0)
      .map((f) => {
        const cleanFilter: FilterConditionDSL = {
          field: f.field.trim(),
          operator: f.operator,
        };
        if (f.operator !== 'is_null' && f.operator !== 'is_not_null') {
          cleanFilter.value = f.value ?? null;
        }
        if (f.scope_entity && f.scope_entity.trim()) {
          cleanFilter.scope_entity = f.scope_entity.trim();
        }
        return cleanFilter;
      }),
    limit: dsl.limit ?? 500,
    dry_run: Boolean(dsl.dry_run),
  };

  if (dsl.domain && dsl.domain.trim()) {
    sanitized.domain = dsl.domain.trim();
  } else {
    sanitized.domain = null;
  }

  if (dsl.time_dimension && dsl.time_dimension.name.trim()) {
    const start = dsl.time_dimension.date_range?.[0]?.trim() ?? '';
    const end = dsl.time_dimension.date_range?.[1]?.trim() ?? '';
    sanitized.time_dimension = {
      name: dsl.time_dimension.name.trim(),
      granularity: dsl.time_dimension.granularity ?? 'none',
      date_range: start && end ? [start, end] : null,
    };
  } else {
    sanitized.time_dimension = null;
  }

  if (dsl.join_hints && Object.keys(dsl.join_hints).length > 0) {
    sanitized.join_hints = dsl.join_hints;
  }

  if (dsl.unshared_dimension_mode) {
    sanitized.unshared_dimension_mode = dsl.unshared_dimension_mode;
  }

  if (dsl.order_by && dsl.order_by.length > 0) {
    sanitized.order_by = dsl.order_by.filter((o) => o.field.trim().length > 0);
  }

  return sanitized;
}

export function searchSemanticAssets(
  payload: SearchAssetsInput,
): Promise<SearchAssetsResponse> {
  const body: SearchAssetsInput = {
    query: payload.query.trim(),
    top_k: payload.top_k ?? 5,
  };
  if (payload.domain && payload.domain.trim()) {
    body.domain = payload.domain.trim();
  }
  if (payload.asset_types && payload.asset_types.length > 0) {
    body.asset_types = payload.asset_types;
  }
  return apiFetch<SearchAssetsResponse>('/api/v1/agent/tools/search_semantic_assets', {
    method: 'POST',
    body: JSON.stringify(body),
  });
}

export function getModelDetails(
  payload: GetModelDetailsInput,
): Promise<GetModelDetailsResponse> {
  const body: GetModelDetailsInput = {};
  if (payload.entity_names && payload.entity_names.length > 0) {
    body.entity_names = payload.entity_names;
  }
  if (payload.metric_names && payload.metric_names.length > 0) {
    body.metric_names = payload.metric_names;
  }
  if (payload.domain && payload.domain.trim()) {
    body.domain = payload.domain.trim();
  }
  return apiFetch<GetModelDetailsResponse>('/api/v1/agent/tools/get_model_details', {
    method: 'POST',
    body: JSON.stringify(body),
  });
}

export function lookupDimensionValues(
  payload: LookupDimensionValuesInput,
): Promise<LookupDimensionValuesResponse> {
  const body: LookupDimensionValuesInput = {
    entity: payload.entity.trim(),
    dimension: payload.dimension.trim(),
    keyword: payload.keyword ?? '',
    limit: payload.limit ?? 10,
  };
  if (payload.domain && payload.domain.trim()) {
    body.domain = payload.domain.trim();
  }
  return apiFetch<LookupDimensionValuesResponse>(
    '/api/v1/agent/tools/lookup_dimension_values',
    {
      method: 'POST',
      body: JSON.stringify(body),
    },
  );
}

export function executeSemanticQuery(
  payload: SemanticQueryDSL,
): Promise<ExecuteSemanticQueryResponse> {
  return apiFetch<ExecuteSemanticQueryResponse>(
    '/api/v1/agent/tools/execute_semantic_query',
    {
      method: 'POST',
      body: JSON.stringify(sanitizeSemanticQueryDsl(payload)),
    },
  );
}

export function executeExploratoryQuery(
  payload: ExploratoryQueryDSL,
): Promise<ExecuteExploratoryQueryResponse> {
  return apiFetch<ExecuteExploratoryQueryResponse>('/api/v1/agent/tools/execute_exploratory_query', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export interface ExplainQueryLineageResponse {
  query_id: string;
  trace_id: string | null;
  status: string;
  lineage: {
    tool_name?: string | null;
    domain?: string | null;
    datasource?: string | null;
    status?: string | null;
    governance_status?: string | null;
    physical_tables?: string[];
    metric_definitions?: Record<string, string>;
    applied_filters?: string[];
    join_paths?: string[];
    mandatory_filter_policies?: string[];
    caveats?: string[];
    masked_columns?: string[];
    request_dsl?: Record<string, unknown> | null;
    compiled_sql?: string | null;
    compile_ms?: number | null;
    exec_ms?: number | null;
    row_count?: number | null;
    is_truncated?: boolean | null;
    error_code?: string | null;
    created_at?: string | null;
    root_entity?: string;
  };
}

export function explainQueryLineage(queryId: string): Promise<ExplainQueryLineageResponse> {
  return apiFetch<ExplainQueryLineageResponse>('/api/v1/agent/tools/explain_query_lineage', {
    method: 'POST',
    body: JSON.stringify({ query_id: queryId }),
  });
}

export function useSearchSemanticAssetsMutation(
  options?: UseMutationOptions<SearchAssetsResponse, Error, SearchAssetsInput>,
) {
  return useMutation({
    ...options,
    mutationFn: searchSemanticAssets,
  });
}

export function useGetModelDetailsMutation(
  options?: UseMutationOptions<GetModelDetailsResponse, Error, GetModelDetailsInput>,
) {
  return useMutation({
    ...options,
    mutationFn: getModelDetails,
  });
}

export function useLookupDimensionValuesMutation(
  options?: UseMutationOptions<
    LookupDimensionValuesResponse,
    Error,
    LookupDimensionValuesInput
  >,
) {
  return useMutation({
    ...options,
    mutationFn: lookupDimensionValues,
  });
}

export function useExecuteSemanticQueryMutation(
  options?: UseMutationOptions<ExecuteSemanticQueryResponse, Error, SemanticQueryDSL>,
) {
  return useMutation({
    ...options,
    mutationFn: executeSemanticQuery,
  });
}

export function useExecuteExploratoryQueryMutation(
  options?: UseMutationOptions<ExecuteExploratoryQueryResponse, Error, ExploratoryQueryDSL>,
) {
  return useMutation({ ...options, mutationFn: executeExploratoryQuery });
}

// ---------------------------------------------------------------------------
// Built-in agent: natural-language question -> bounded tool loop -> answer
// ---------------------------------------------------------------------------

export type AgentRunStatus = 'completed' | 'iteration_limit' | 'deadline_exceeded' | 'failed';
export type AgentToolOutcome = 'success' | 'error';
export type GovernanceStatus = 'verified' | 'unverified' | 'mixed' | 'none';

export interface AskRequest {
  question: string;
  dry_run?: boolean;
  domain?: string | null;
  /** Opts the run into a stored conversation: prior turns become context, the run is saved as a turn. */
  conversation_id?: string | null;
}

export interface AgentToolError {
  error_code: string;
  http_status: number;
  retryable_by_agent: boolean;
  message: string;
  details: Record<string, unknown>;
  suggested_fix: string;
  trace_id: string;
}

export interface ToolCallSummary {
  turn: number;
  tool: string;
  status: AgentToolOutcome;
  error_code: string | null;
  duration_ms: number;
  query_id: string | null;
}

export interface AgentLlmUsage {
  model: string | null;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  llm_calls: number;
  llm_ms: number;
}

export interface AgentRunStartedEvent {
  event: 'run_started';
  run_id: string;
  trace_id: string;
  dry_run: boolean;
  model: string;
}

export interface AgentToolCallEvent {
  event: 'tool_call';
  turn: number;
  call_id: string;
  tool: string;
  arguments: Record<string, unknown>;
}

export interface AgentToolResultEvent {
  event: 'tool_result';
  turn: number;
  call_id: string;
  tool: string;
  status: AgentToolOutcome;
  duration_ms: number;
  error_code: string | null;
  result: Record<string, unknown> | null;
  llm_rows_shown: number | null;
}

export interface AgentAnswerEvent {
  event: 'answer';
  text: string;
  governance_status: GovernanceStatus;
  query_ids: string[];
}

export interface AgentRunFinishedEvent {
  event: 'run_finished';
  run_id: string;
  trace_id: string;
  status: AgentRunStatus;
  dry_run: boolean;
  turns: number;
  tool_calls: ToolCallSummary[];
  answer: string | null;
  governance_status: GovernanceStatus;
  query_ids: string[];
  usage: AgentLlmUsage;
  duration_ms: number;
  error: AgentToolError | null;
  /** Set when the run continued a stored conversation; seq is null if the turn could not be saved. */
  conversation_id: string | null;
  conversation_seq: number | null;
}

export type AgentRunEvent =
  | AgentRunStartedEvent
  | AgentToolCallEvent
  | AgentToolResultEvent
  | AgentAnswerEvent
  | AgentRunFinishedEvent;

export interface AgentRunResult {
  events: AgentRunEvent[];
  finished: AgentRunFinishedEvent;
}

// ---------------------------------------------------------------------------
// Stored conversations (private to the caller, scoped server-side)
// ---------------------------------------------------------------------------

export interface AgentTurnToolCall {
  turn: number;
  tool: string;
  status: AgentToolOutcome;
  error_code: string | null;
  duration_ms: number;
  query_id: string | null;
  arguments: Record<string, unknown>;
  result: Record<string, unknown> | null;
}

export interface AgentTurn {
  id: string;
  seq: number;
  question: string;
  dry_run: boolean;
  domain: string | null;
  run_id: string;
  trace_id: string;
  status: AgentRunStatus;
  answer: string | null;
  governance_status: GovernanceStatus;
  query_ids: string[];
  tool_calls: AgentTurnToolCall[];
  usage: AgentLlmUsage;
  error: AgentToolError | null;
  duration_ms: number;
  created_at: string;
}

export interface AgentConversationSummary {
  id: string;
  title: string;
  created_at: string;
  updated_at: string;
  turn_count: number;
  last_status: AgentRunStatus | null;
}

export interface AgentConversationDetail extends AgentConversationSummary {
  turns: AgentTurn[];
}

export interface AgentConversationPage {
  items: AgentConversationSummary[];
  total: number;
  limit: number;
  offset: number;
}

export const conversationKeys = {
  all: ['agent', 'conversations'] as const,
  list: () => ['agent', 'conversations', 'list'] as const,
  detail: (id: string) => ['agent', 'conversations', 'detail', id] as const,
};

export function createConversation(title?: string | null): Promise<AgentConversationSummary> {
  return apiFetch<AgentConversationSummary>('/api/v1/agent/conversations', {
    method: 'POST',
    body: JSON.stringify(title && title.trim() ? { title: title.trim() } : {}),
  });
}

export function listConversations(): Promise<AgentConversationPage> {
  return apiFetch<AgentConversationPage>('/api/v1/agent/conversations?limit=50&offset=0');
}

export function getConversation(id: string): Promise<AgentConversationDetail> {
  return apiFetch<AgentConversationDetail>(
    `/api/v1/agent/conversations/${encodeURIComponent(id)}`,
  );
}

export function deleteConversation(id: string): Promise<void> {
  return apiFetch<void>(`/api/v1/agent/conversations/${encodeURIComponent(id)}`, {
    method: 'DELETE',
  });
}

export function useConversationListQuery() {
  return useQuery({ queryKey: conversationKeys.list(), queryFn: listConversations });
}

export function useConversationQuery(id: string | null) {
  return useQuery({
    queryKey: conversationKeys.detail(id ?? ''),
    queryFn: () => getConversation(id ?? ''),
    enabled: Boolean(id),
  });
}

export function useCreateConversationMutation() {
  return useMutation({ mutationFn: createConversation });
}

export function useDeleteConversationMutation() {
  return useMutation({ mutationFn: deleteConversation });
}

function isAgentRunEvent(value: unknown): value is AgentRunEvent {
  return typeof value === 'object' && value !== null && typeof (value as AgentRunEvent).event === 'string';
}

function parseSseDataLines(buffer: string): { events: AgentRunEvent[]; rest: string } {
  const events: AgentRunEvent[] = [];
  let rest = buffer;
  let boundary = rest.indexOf('\n\n');
  while (boundary !== -1) {
    const frame = rest.slice(0, boundary);
    rest = rest.slice(boundary + 2);
    for (const line of frame.split('\n')) {
      if (line.startsWith('data:')) {
        const payload = line.slice(5).trim();
        if (payload) {
          try {
            const parsed: unknown = JSON.parse(payload);
            if (isAgentRunEvent(parsed)) events.push(parsed);
          } catch {
            // ignore malformed frames; the terminal run_finished event still ends the stream
          }
        }
      }
    }
    boundary = rest.indexOf('\n\n');
  }
  return { events, rest };
}

/**
 * POST /api/v1/agent/ask with SSE. Emits every run event as it arrives and resolves with the
 * terminal `run_finished` event. Pre-flight failures (validation, not configured, rate limit)
 * reject with an ApiError built by the same normalizer apiFetch uses.
 */
export async function streamAgentAsk(
  request: AskRequest,
  onEvent: (event: AgentRunEvent) => void,
  signal?: AbortSignal,
): Promise<AgentRunFinishedEvent> {
  const headers = new Headers({
    'Accept': 'text/event-stream',
    'Content-Type': 'application/json',
  });
  const token = getStoredToken();
  if (token) headers.set('Authorization', `Bearer ${token}`);

  const response = await fetch('/api/v1/agent/ask', {
    method: 'POST',
    headers,
    body: JSON.stringify(request),
    signal,
  });

  const headerTraceId = response.headers.get('X-Trace-Id');
  if (headerTraceId) setLastTraceId(headerTraceId);

  if (!response.ok) {
    let payload: unknown = null;
    try {
      payload = await response.json();
    } catch {
      payload = null;
    }
    if (response.status === 401) notifyUnauthorized();
    throw normalizeApiError(response.status, response.statusText, payload, headerTraceId);
  }

  const contentType = response.headers.get('Content-Type') ?? '';
  if (!contentType.includes('text/event-stream') || !response.body) {
    // Server fell back to a single JSON run object.
    const body = (await response.json()) as AgentRunResult;
    for (const event of body.events ?? []) onEvent(event);
    return body.finished;
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let finished: AgentRunFinishedEvent | null = null;
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const parsed = parseSseDataLines(buffer);
    buffer = parsed.rest;
    for (const event of parsed.events) {
      if (event.event === 'run_finished') finished = event;
      onEvent(event);
    }
  }
  buffer += decoder.decode();
  for (const event of parseSseDataLines(buffer).events) {
    if (event.event === 'run_finished') finished = event;
    onEvent(event);
  }
  if (!finished) {
    throw new Error('Agent stream ended without a run_finished event');
  }
  return finished;
}
