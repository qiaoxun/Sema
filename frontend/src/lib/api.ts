export type DialectName =
  | 'postgresql'
  | 'mysql'
  | 'clickhouse'
  | 'trino'
  | 'snowflake'
  | 'bigquery'
  | 'duckdb'
  | (string & {});

export interface CallerIdentity {
  tenant_id: string;
  user_id: string;
  roles: string[];
  org_scopes: string[];
  allow_unbounded_partition_scan: boolean;
  can_view_compiled_sql: boolean;
  trace_id: string;
  is_admin: boolean;
  is_platform_admin: boolean;
  must_change_password?: boolean;
}

export interface LoginResponse {
  access_token: string;
  token_type: 'bearer';
  expires_in: number;
  caller: CallerIdentity;
}

export interface DatasourcePublic {
  id: string;
  name: string;
  tenant_id: string | null;
  dialect: DialectName;
  host: string;
  port: number;
  database_name: string;
  username: string;
  secret_kid: string;
  ssl_mode: string;
  pool_config: Record<string, unknown>;
  max_limit_rows: number;
  query_timeout_sec: number;
  config_hash: string;
  created_at: string;
  updated_at: string;
}

export interface ConnectionTestResponse {
  ok: boolean;
  latency_ms: number;
  read_only: boolean;
  grants: string[];
  error: string | null;
}

export interface CrawledColumnSpec {
  name: string;
  type: string;
  nullable: boolean;
  comment: string | null;
  is_pk: boolean;
}

export interface StoredTableSnapshot {
  schema_name: string;
  table_name: string;
  table_comment: string | null;
  columns_json: CrawledColumnSpec[];
  partition_info: Record<string, unknown> | null;
  crawled_at: string | null;
}

export interface DomainSummary {
  domain: string;
  display_name: string | null;
  tenant_id: string | null;
  datasource_id: string;
  datasource_name: string | null;
  published_version_id: string | null;
  version_num: number | null;
  checksum_sha256: string | null;
  updated_at: string | null;
}

export interface ModelVersionSummary {
  id: string;
  version_num: number;
  status: string;
  checksum_sha256: string;
  created_by: string;
  published_at: string | null;
  created_at: string | null;
}

export interface ValidationIssue {
  rule_id: string;
  severity: 'ERROR' | 'WARN';
  message: string;
  file_path: string | null;
  line: number | null;
  asset_id: string | null;
  remediation: string | null;
}

export interface ValidationResult {
  valid: boolean;
  error_count: number;
  warning_count: number;
  issues: ValidationIssue[];
}

export interface PublishResult {
  domain: string;
  version_id: string;
  version_num: number;
  checksum_sha256: string;
  assets_indexed: number;
  warnings: string[];
}

export interface AuditLogEntry {
  query_id: string;
  trace_id: string;
  tenant_id: string;
  user_id: string;
  tool_name: string;
  domain_name: string | null;
  datasource_name: string | null;
  request_dsl: Record<string, unknown> | null;
  compiled_sql: string | null;
  status: string;
  error_code: string | null;
  db_error_code: string | null;
  compile_ms: number | null;
  exec_ms: number | null;
  row_count: number | null;
  is_truncated: boolean | null;
  created_at: string;
}

export interface AuditQueryPage {
  items: AuditLogEntry[];
  total: number;
  limit: number;
  offset: number;
}

export interface ManagedUser {
  id: string;
  username: string;
  tenant_id: string;
  roles: string[];
  org_scopes: string[];
  is_active: boolean;
  must_change_password: boolean;
  version: number;
  last_login_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface ManagedUserPage {
  items: ManagedUser[];
  total: number;
  limit: number;
  offset: number;
}

export interface AdminAuditEvent {
  event_id: string;
  tenant_id: string;
  actor_tenant_id: string;
  actor_user_id: string;
  target_user_id: string | null;
  target_username: string;
  action: string;
  before_state: Record<string, unknown> | null;
  after_state: Record<string, unknown> | null;
  reason: string | null;
  trace_id: string;
  outcome: 'success' | 'failure';
  created_at: string;
}

export interface AdminAuditPage {
  items: AdminAuditEvent[];
  total: number;
  limit: number;
  offset: number;
}

export interface ManagedUsersQuery {
  q?: string;
  tenant_id?: string;
  role?: string;
  is_active?: boolean;
  sort?: 'username' | 'created_at' | 'updated_at';
  direction?: 'asc' | 'desc';
  limit?: number;
  offset?: number;
}


export interface SearchEntityHit {
  domain: string;
  name: string;
  display_name: string | null;
  summary: string | null;
  caveats: string[];
  dimensions: string[];
  score: number;
}

export interface SearchMetricHit {
  domain: string;
  name: string;
  display_name: string | null;
  entity: string | null;
  type: string | null;
  description: string | null;
  unit: string | null;
  synonyms: string[];
  score: number;
}

export interface SearchGlossaryHit {
  domain: string;
  term: string;
  synonyms: string[];
  definition: string | null;
  mapped_metrics: string[];
  score: number;
}

export interface SearchVerifiedQueryHit {
  domain: string;
  id: string;
  question: string;
  metrics: string[];
  dimensions: string[];
  dsl: Record<string, unknown>;
  score: number;
}

export interface SearchAssetsResponse {
  entities: SearchEntityHit[];
  metrics: SearchMetricHit[];
  glossary: SearchGlossaryHit[];
  verified_queries: SearchVerifiedQueryHit[];
  search_mode: 'hybrid' | 'lexical_fallback';
  degraded: boolean;
}

export interface EnumPreviewItem {
  value: string;
  aliases: string[];
}

export interface DimensionDetailModel {
  name: string;
  type: string;
  description: string | null;
  granularity: string[];
  allow_live_lookup: boolean;
  enum_preview: EnumPreviewItem[];
  enum_truncated: boolean;
}

export interface PartitionRequirementModel {
  required: boolean;
  column: string | null;
  dimension: string | null;
  max_range_days: number | null;
  time_unit: string | null;
}

export interface RelationshipPathModel {
  edge_name: string;
  source_entity: string;
  target_entity: string;
  cardinality: string;
  join_type: string;
  role_prefix: string;
  description: string | null;
}

export interface EntityDetailModel {
  domain: string;
  name: string;
  display_name: string | null;
  description: string | null;
  primary_key: string;
  default_time_dimension: string | null;
  partition: PartitionRequirementModel | null;
  caveats: string[];
  dimensions: DimensionDetailModel[];
  relationships: RelationshipPathModel[];
}

export interface MetricDetailModel {
  domain: string;
  name: string;
  display_name: string | null;
  type: string;
  entity: string | null;
  expression: string | null;
  base_metric: string | null;
  base_expression: string | null;
  filters: string[];
  non_additive: boolean;
  unit: string | null;
  description: string | null;
}

export interface DomainSummaryModel {
  domain: string;
  display_name: string | null;
  datasource: string;
  timezone: string;
  entities: string[];
  metrics: string[];
}

export interface GetModelDetailsResponse {
  domains: DomainSummaryModel[];
  entities: EntityDetailModel[];
  metrics: MetricDetailModel[];
  exploratory?: ExploratoryMetadataModel | null;
}

export interface ExploratoryDimensionCapabilityModel {
  name: string;
  type: string;
  functions: string[];
}

export interface ExploratoryMeasureCapabilityModel {
  name: string;
  type: string;
  functions: string[];
}

export interface ExploratoryEntityCapabilityModel {
  name: string;
  available: true;
  dimensions: ExploratoryDimensionCapabilityModel[];
  measures: ExploratoryMeasureCapabilityModel[];
}

export interface ExploratoryDomainCapabilityModel {
  domain: string;
  entities: ExploratoryEntityCapabilityModel[];
  limits: Record<string, number>;
}

export interface ExploratoryMetadataModel {
  domains: ExploratoryDomainCapabilityModel[];
}

export interface EnumMatchItem {
  value: string;
  aliases: string[];
  confidence: number;
  source: 'dictionary' | 'sample_cache' | 'live';
}

export interface LookupDimensionValuesResponse {
  entity: string;
  dimension: string;
  matches: EnumMatchItem[];
}

export interface OutputColumnModel {
  name: string;
  type: string;
  role: 'dimension' | 'time_dimension' | 'metric';
  non_additive: boolean;
}

export interface LineageSummaryModel {
  datasource: string;
  applied_filters: string[];
  metric_definitions: Record<string, string>;
  compiled_sql: string | null;
}

export interface ExecuteSemanticQueryResponse {
  query_id: string;
  trace_id: string;
  dry_run: boolean;
  columns: OutputColumnModel[];
  rows: Record<string, unknown>[];
  row_count: number;
  is_truncated: boolean;
  truncation_reason: string | null;
  execution_time_ms: number;
  lineage_summary: LineageSummaryModel;
}

export interface ExploratoryNormalizedQueryModel {
  root_entity: string;
  aggregations: Record<string, unknown>[];
  dimensions: string[];
  time_dimension: Record<string, unknown> | null;
  filters: Record<string, unknown>[];
  having: Record<string, unknown>[];
  order_by: Record<string, unknown>[];
}

export interface ExploratoryLineageSummaryModel {
  datasource: string;
  root_entity: string;
  join_paths: string[];
  mandatory_filter_policies: string[];
  applied_filters: string[];
  caveats: string[];
  compiled_sql: string | null;
}

export interface ExecuteExploratoryQueryResponse {
  query_id: string;
  trace_id: string;
  query_type: 'exploratory';
  governance_status: 'unverified';
  warning: string;
  dry_run: boolean;
  normalized_query: ExploratoryNormalizedQueryModel;
  columns: Array<{ name: string; type: string; role: 'dimension' | 'time_dimension' | 'aggregation' }>;
  rows: Record<string, unknown>[];
  row_count: number;
  is_truncated: boolean;
  truncation_reason: string | null;
  execution_time_ms: number;
  lineage_summary: ExploratoryLineageSummaryModel;
}

export interface SelfHealingErrorPayload {
  error_code: string;
  http_status?: number;
  retryable_by_agent?: boolean;
  message: string;
  details?: Record<string, unknown>;
  suggested_fix?: string;
  trace_id?: string;
}

export interface HealthzResponse {
  status: string;
}

export interface ReadyzResponse {
  status: string;
  meta_db?: boolean;
  ir_cache?: boolean;
}

export type SystemSettingsCategory =
  | 'retrieval'
  | 'agent'
  | 'auth'
  | 'pools'
  | 'observability'
  | 'mcp'
  | 'boot';

export type SystemSettingsApplyMode = 'hot' | 'restart_required' | 'read_only';

export type SystemSettingsValueType =
  | 'string'
  | 'nullable_string'
  | 'int'
  | 'float'
  | 'bool'
  | 'string_list'
  | 'secret'
  | 'enum';

export interface SystemSettingsItem {
  key: string;
  category: SystemSettingsCategory;
  value_type: SystemSettingsValueType;
  apply_mode: SystemSettingsApplyMode;
  description: string;
  secret: boolean;
  editable: boolean;
  value: unknown;
  env_default: unknown;
  configured: boolean;
  modified: boolean;
  restart_pending: boolean;
  options: string[];
  min_value: number | null;
  max_value: number | null;
}

export interface SystemSettingsSnapshot {
  version: number;
  updated_at: string | null;
  updated_by: string | null;
  pending_restart_keys: string[];
  items: SystemSettingsItem[];
}

export interface EmbeddingTestResponse {
  ok: boolean;
  latency_ms: number;
  dimension: number | null;
  error: string | null;
  error_reason: string | null;
}

export type McpTokenStatus = 'active' | 'revoked' | 'expired';
export type McpTokenExpiryPreset = '7d' | '30d' | '90d' | '1y' | 'never';

export interface McpTokenRecord {
  id: string;
  name: string;
  tenant_id: string;
  subject: string;
  roles: string[];
  org_scopes: string[];
  token_prefix: string;
  expires_at: string | null;
  created_by: string;
  created_at: string;
  revoked_at: string | null;
  revoked_by: string | null;
  last_used_at: string | null;
  status: McpTokenStatus;
}

export interface McpTokenPage {
  items: McpTokenRecord[];
  total: number;
  limit: number;
  offset: number;
}

export interface McpTokenCreateInput {
  name: string;
  subject: string;
  tenant_id?: string | null;
  roles: string[];
  org_scopes: string[];
  expires_in: McpTokenExpiryPreset;
}

export interface McpTokenCreateResponse {
  token: string;
  record: McpTokenRecord;
}

export interface McpTokenOptionsResponse {
  allowed_roles: string[];
  default_tenant_id: string;
  can_select_tenant: boolean;
  hs256_enabled: boolean;
}

const TOKEN_STORAGE_KEY = 'sl_bearer_token';

let lastTraceId: string | null = null;
const traceListeners = new Set<(traceId: string | null) => void>();
const unauthorizedListeners = new Set<() => void>();

export function getStoredToken(): string | null {
  try {
    const raw = sessionStorage.getItem(TOKEN_STORAGE_KEY);
    return raw && raw.trim() ? raw.trim() : null;
  } catch {
    return null;
  }
}

export function setStoredToken(token: string | null): void {
  try {
    if (token && token.trim()) {
      sessionStorage.setItem(TOKEN_STORAGE_KEY, token.trim());
    } else {
      sessionStorage.removeItem(TOKEN_STORAGE_KEY);
    }
  } catch {
    // ignore storage failures
  }
}

export function getLastTraceId(): string | null {
  return lastTraceId;
}

export function setLastTraceId(traceId: string | null): void {
  const normalized = traceId && traceId.trim() ? traceId.trim() : null;
  if (normalized === lastTraceId) {
    return;
  }
  lastTraceId = normalized;
  for (const listener of traceListeners) {
    listener(lastTraceId);
  }
}

export function subscribeLastTraceId(listener: (traceId: string | null) => void): () => void {
  traceListeners.add(listener);
  return () => {
    traceListeners.delete(listener);
  };
}

export function subscribeUnauthorized(listener: () => void): () => void {
  unauthorizedListeners.add(listener);
  return () => {
    unauthorizedListeners.delete(listener);
  };
}

export function notifyUnauthorized(): void {
  for (const listener of unauthorizedListeners) {
    listener();
  }
}

export class ApiError extends Error {
  readonly status: number;
  readonly errorCode: string;
  readonly traceId: string | null;
  readonly details: Record<string, unknown> | undefined;
  readonly suggestedFix: string | undefined;
  readonly retryableByAgent: boolean | undefined;
  readonly raw: unknown;

  constructor(params: {
    status: number;
    errorCode: string;
    message: string;
    traceId?: string | null;
    details?: Record<string, unknown>;
    suggestedFix?: string;
    retryableByAgent?: boolean;
    raw?: unknown;
  }) {
    super(params.message);
    this.name = 'ApiError';
    this.status = params.status;
    this.errorCode = params.errorCode;
    this.traceId = params.traceId ?? null;
    this.details = params.details;
    this.suggestedFix = params.suggestedFix;
    this.retryableByAgent = params.retryableByAgent;
    this.raw = params.raw;
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function normalizeApiError(
  status: number,
  statusText: string,
  payload: unknown,
  headerTraceId: string | null,
): ApiError {
  if (isRecord(payload)) {
    // 1. SelfHealingError / AgentToolErrorPayload or direct { error_code, message }
    if (typeof payload.error_code === 'string' || typeof payload.message === 'string') {
      const traceId =
        typeof payload.trace_id === 'string' ? payload.trace_id : headerTraceId;
      return new ApiError({
        status,
        errorCode:
          typeof payload.error_code === 'string' ? payload.error_code : `HTTP_${status}`,
        message:
          typeof payload.message === 'string'
            ? payload.message
            : statusText || `HTTP ${status}`,
        traceId,
        details: isRecord(payload.details) ? payload.details : undefined,
        suggestedFix:
          typeof payload.suggested_fix === 'string' ? payload.suggested_fix : undefined,
        retryableByAgent:
          typeof payload.retryable_by_agent === 'boolean'
            ? payload.retryable_by_agent
            : undefined,
        raw: payload,
      });
    }

    // 2. FastAPI HTTPException { detail: ... }
    if ('detail' in payload) {
      const detail = payload.detail;
      if (isRecord(detail)) {
        return new ApiError({
          status,
          errorCode:
            typeof detail.error_code === 'string' ? detail.error_code : `HTTP_${status}`,
          message:
            typeof detail.message === 'string'
              ? detail.message
              : statusText || `HTTP ${status}`,
          traceId: headerTraceId,
          details: isRecord(detail.details) ? detail.details : detail,
          suggestedFix:
            typeof detail.suggested_fix === 'string' ? detail.suggested_fix : undefined,
          raw: payload,
        });
      }
      if (typeof detail === 'string') {
        return new ApiError({
          status,
          errorCode: `HTTP_${status}`,
          message: detail,
          traceId: headerTraceId,
          raw: payload,
        });
      }
      if (Array.isArray(detail) && detail.length > 0) {
        const firstMsg =
          isRecord(detail[0]) && typeof detail[0].msg === 'string'
            ? detail[0].msg
            : `Validation failed (HTTP ${status})`;
        return new ApiError({
          status,
          errorCode: 'VALIDATION_ERROR',
          message: firstMsg,
          traceId: headerTraceId,
          raw: payload,
        });
      }
    }
  }

  return new ApiError({
    status,
    errorCode: `HTTP_${status}`,
    message: typeof payload === 'string' && payload.trim() ? payload : statusText || `HTTP ${status}`,
    traceId: headerTraceId,
    raw: payload,
  });
}

export interface ApiFetchOptions extends RequestInit {
  token?: string | null;
  skipAuth?: boolean;
  skipUnauthorizedEvent?: boolean;
}

export async function apiFetch<T>(
  path: string,
  options: ApiFetchOptions = {},
): Promise<T> {
  const {
    token,
    skipAuth = false,
    skipUnauthorizedEvent = false,
    headers: initHeaders,
    body,
    ...rest
  } = options;

  const headers = new Headers(initHeaders);

  if (!skipAuth) {
    const resolvedToken = token !== undefined ? token : getStoredToken();
    if (resolvedToken && !headers.has('Authorization')) {
      headers.set('Authorization', `Bearer ${resolvedToken}`);
    }
  }

  if (typeof body === 'string' && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }

  if (!headers.has('Accept')) {
    headers.set('Accept', 'application/json');
  }

  const response = await fetch(path, {
    ...rest,
    headers,
    body,
  });

  const headerTraceId = response.headers.get('X-Trace-Id');
  if (headerTraceId) {
    setLastTraceId(headerTraceId);
  }

  let parsedBody: unknown = null;
  if (response.status !== 204) {
    const contentType = response.headers.get('Content-Type') ?? '';
    if (contentType.includes('application/json')) {
      try {
        parsedBody = await response.json();
      } catch {
        parsedBody = null;
      }
    } else {
      try {
        const text = await response.text();
        if (text) {
          try {
            parsedBody = JSON.parse(text);
          } catch {
            parsedBody = text;
          }
        }
      } catch {
        parsedBody = null;
      }
    }
  }

  if (!response.ok) {
    if (response.status === 401 && !skipUnauthorizedEvent) {
      notifyUnauthorized();
    }
    throw normalizeApiError(response.status, response.statusText, parsedBody, headerTraceId);
  }

  return parsedBody as T;
}
