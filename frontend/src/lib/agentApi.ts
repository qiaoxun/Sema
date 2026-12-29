import { useMutation, type UseMutationOptions } from '@tanstack/react-query';
import {
  apiFetch,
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
