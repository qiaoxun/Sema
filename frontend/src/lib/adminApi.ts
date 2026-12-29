import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseMutationOptions,
  type UseQueryOptions,
} from '@tanstack/react-query';
import {
  apiFetch,
  type AuditQueryPage,
  type AdminAuditPage,
  type ManagedUser,
  type ManagedUserPage,
  type ManagedUsersQuery,
  type McpTokenCreateInput,
  type McpTokenCreateResponse,
  type McpTokenOptionsResponse,
  type McpTokenPage,
  type McpTokenRecord,
  type McpTokenStatus,
  type ConnectionTestResponse,
  type DatasourcePublic,
  type DialectName,
  type DomainSummary,
  type EmbeddingTestResponse,
  type ModelVersionSummary,
  type PublishResult,
  type StoredTableSnapshot,
  type SystemSettingsSnapshot,
  type ValidationResult,
} from './api';

export interface DatasourceCreateInput {
  name: string;
  dialect: DialectName;
  host: string;
  port: number;
  database_name: string;
  username: string;
  password: string;
  tenant_id?: string | null;
  ssl_mode?: string;
  pool_config?: Record<string, unknown>;
  max_limit_rows?: number;
  query_timeout_sec?: number;
}

export interface DatasourceUpdateInput {
  name?: string;
  dialect?: DialectName;
  host?: string;
  port?: number;
  database_name?: string;
  username?: string;
  password?: string;
  tenant_id?: string | null;
  ssl_mode?: string;
  pool_config?: Record<string, unknown>;
  max_limit_rows?: number;
  query_timeout_sec?: number;
}

export interface DatasourceDeleteResponse {
  deleted: boolean;
  id: string;
  name: string;
}

export interface CrawlDatasourceInput {
  schemas: string[];
}

export interface CrawlDatasourceResponse {
  datasource_id: string;
  tables_crawled: number;
  snapshots: StoredTableSnapshot[];
}

export interface ModelBundleValidateInput {
  files: Record<string, string>;
}

export interface ModelPublishInput {
  files: Record<string, string>;
  tenant_id?: string | null;
  datasource_id?: string | null;
}

export interface ModelExportResponse {
  domain?: string;
  tenant_id?: string | null;
  datasource_id?: string | null;
  files: Record<string, string>;
  [key: string]: unknown;
}

export interface AuditQueryParams {
  user_id?: string;
  status?: string;
  query_id?: string;
  domain_name?: string;
  tenant_id?: string;
  start_time?: string;
  end_time?: string;
  limit?: number;
  offset?: number;
}

export interface CreateManagedUserInput {
  username: string;
  password: string;
  tenant_id?: string;
  confirm_new_tenant?: boolean;
  roles: string[];
  org_scopes: string[];
  reason?: string;
}

export interface UpdateManagedUserInput {
  version: number;
  roles?: string[];
  org_scopes?: string[];
  tenant_id?: string;
  confirm_new_tenant?: boolean;
  is_active?: boolean;
  reason?: string;
}

export interface ResetManagedUserPasswordInput {
  version: number;
  password: string;
  reason: string;
}

export interface RevokeManagedUserSessionsInput {
  version: number;
  reason: string;
}

export interface SystemSettingsUpdateInput {
  version: number;
  updates: Record<string, unknown>;
  reset_keys: string[];
  secret_updates: Record<string, string | null>;
  reason: string;
}

export interface EmbeddingTestInput {
  embed_base_url?: string;
  embed_model?: string;
  embed_dim?: number;
  embed_timeout_ms?: number;
  embed_api_key?: string;
  clear_api_key?: boolean;
}

export const adminKeys = {
  all: ['admin'] as const,
  datasources: () => ['admin', 'datasources'] as const,
  datasourceSnapshots: (datasourceId: string, schemaName?: string) =>
    ['admin', 'datasources', datasourceId, 'snapshots', schemaName ?? ''] as const,
  models: () => ['admin', 'models'] as const,
  modelVersions: (domain: string) => ['admin', 'models', domain, 'versions'] as const,
  modelExport: (domain: string) => ['admin', 'models', domain, 'export'] as const,
  audit: (params: AuditQueryParams = {}) => ['admin', 'audit', params] as const,
  users: (params: ManagedUsersQuery = {}) => ['admin', 'users', params] as const,
  user: (id: string) => ['admin', 'users', id] as const,
  userAudit: (id: string, limit = 25, offset = 0) => ['admin', 'users', id, 'audit', limit, offset] as const,
  tenants: () => ['admin', 'users', 'tenants'] as const,
  systemSettings: () => ['admin', 'systemSettings'] as const,
  systemSettingsAudit: (limit = 25, offset = 0) =>
    ['admin', 'systemSettings', 'audit', limit, offset] as const,
  mcpTokens: (params: McpTokensQuery = {}) => ['admin', 'mcpTokens', params] as const,
  mcpTokenOptions: () => ['admin', 'mcpTokens', 'options'] as const,
};

export interface McpTokensQuery {
  tenant_id?: string;
  status?: 'all' | McpTokenStatus;
  search?: string;
  limit?: number;
  offset?: number;
}

// ---------------------------------------------------------------------------
// Raw fetch functions
// ---------------------------------------------------------------------------

export function listDatasources(): Promise<DatasourcePublic[]> {
  return apiFetch<DatasourcePublic[]>('/api/v1/admin/datasources');
}

export function createDatasource(payload: DatasourceCreateInput): Promise<DatasourcePublic> {
  return apiFetch<DatasourcePublic>('/api/v1/admin/datasources', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function updateDatasource(
  datasourceId: string,
  payload: DatasourceUpdateInput,
): Promise<DatasourcePublic> {
  return apiFetch<DatasourcePublic>(
    `/api/v1/admin/datasources/${encodeURIComponent(datasourceId)}`,
    {
      method: 'PUT',
      body: JSON.stringify(payload),
    },
  );
}

export function deleteDatasource(datasourceId: string): Promise<DatasourceDeleteResponse> {
  return apiFetch<DatasourceDeleteResponse>(
    `/api/v1/admin/datasources/${encodeURIComponent(datasourceId)}`,
    {
      method: 'DELETE',
    },
  );
}

export function testDatasource(datasourceId: string): Promise<ConnectionTestResponse> {
  return apiFetch<ConnectionTestResponse>(
    `/api/v1/admin/datasources/${encodeURIComponent(datasourceId)}/test`,
    {
      method: 'POST',
    },
  );
}

export function crawlDatasource(
  datasourceId: string,
  payload: CrawlDatasourceInput,
): Promise<CrawlDatasourceResponse> {
  return apiFetch<CrawlDatasourceResponse>(
    `/api/v1/admin/datasources/${encodeURIComponent(datasourceId)}/crawl`,
    {
      method: 'POST',
      body: JSON.stringify(payload),
    },
  );
}

export function listDatasourceSnapshots(
  datasourceId: string,
  schemaName?: string,
): Promise<StoredTableSnapshot[]> {
  const qs = schemaName && schemaName.trim()
    ? `?schema_name=${encodeURIComponent(schemaName.trim())}`
    : '';
  return apiFetch<StoredTableSnapshot[]>(
    `/api/v1/admin/datasources/${encodeURIComponent(datasourceId)}/snapshots${qs}`,
  );
}

export function listModels(): Promise<DomainSummary[]> {
  return apiFetch<DomainSummary[]>('/api/v1/admin/models');
}

export function listModelVersions(domain: string): Promise<ModelVersionSummary[]> {
  return apiFetch<ModelVersionSummary[]>(
    `/api/v1/admin/models/${encodeURIComponent(domain)}/versions`,
  );
}

export function validateModel(
  domain: string,
  payload: ModelBundleValidateInput,
): Promise<ValidationResult> {
  return apiFetch<ValidationResult>(
    `/api/v1/admin/models/${encodeURIComponent(domain)}/validate`,
    {
      method: 'POST',
      body: JSON.stringify(payload),
    },
  );
}

export function publishModel(
  domain: string,
  payload: ModelPublishInput,
): Promise<PublishResult> {
  return apiFetch<PublishResult>(
    `/api/v1/admin/models/${encodeURIComponent(domain)}/publish`,
    {
      method: 'POST',
      body: JSON.stringify(payload),
    },
  );
}

export function exportModel(domain: string): Promise<ModelExportResponse> {
  return apiFetch<ModelExportResponse>(
    `/api/v1/admin/models/${encodeURIComponent(domain)}/export`,
  );
}

export function queryAuditLogs(params: AuditQueryParams = {}): Promise<AuditQueryPage> {
  const sp = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== '') {
      sp.set(key, String(value));
    }
  }
  const qs = sp.toString();
  return apiFetch<AuditQueryPage>(`/api/v1/admin/audit/queries${qs ? `?${qs}` : ''}`);
}

export function queryManagedUsers(params: ManagedUsersQuery = {}): Promise<ManagedUserPage> {
  const sp = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== '') sp.set(key, String(value));
  }
  const qs = sp.toString();
  return apiFetch<ManagedUserPage>(`/api/v1/admin/users${qs ? `?${qs}` : ''}`);
}

export function queryManagedUser(userId: string): Promise<ManagedUser> {
  return apiFetch<ManagedUser>(`/api/v1/admin/users/${encodeURIComponent(userId)}`);
}

export function queryUserTenants(): Promise<{ items: string[] }> {
  return apiFetch<{ items: string[] }>('/api/v1/admin/users/tenants');
}

export function createManagedUser(payload: CreateManagedUserInput): Promise<ManagedUser> {
  return apiFetch<ManagedUser>('/api/v1/admin/users', { method: 'POST', body: JSON.stringify(payload) });
}

export function updateManagedUser(userId: string, payload: UpdateManagedUserInput): Promise<ManagedUser> {
  return apiFetch<ManagedUser>(`/api/v1/admin/users/${encodeURIComponent(userId)}`, {
    method: 'PATCH', body: JSON.stringify(payload),
  });
}

export function resetManagedUserPassword(userId: string, payload: ResetManagedUserPasswordInput): Promise<ManagedUser> {
  return apiFetch<ManagedUser>(`/api/v1/admin/users/${encodeURIComponent(userId)}/reset-password`, {
    method: 'POST', body: JSON.stringify(payload),
  });
}

export function revokeManagedUserSessions(userId: string, payload: RevokeManagedUserSessionsInput): Promise<ManagedUser> {
  return apiFetch<ManagedUser>(`/api/v1/admin/users/${encodeURIComponent(userId)}/revoke-sessions`, {
    method: 'POST', body: JSON.stringify(payload),
  });
}

export function queryUserAdminAudit(userId: string, limit = 25, offset = 0): Promise<AdminAuditPage> {
  return apiFetch<AdminAuditPage>(
    `/api/v1/admin/users/${encodeURIComponent(userId)}/audit-events?limit=${limit}&offset=${offset}`,
  );
}

export function exportUserAdminAudit(tenantId?: string): Promise<AdminAuditPage> {
  const params = new URLSearchParams({ format: 'json', limit: '1000' });
  if (tenantId) params.set('tenant_id', tenantId);
  return apiFetch<AdminAuditPage>(`/api/v1/admin/users/audit/export?${params.toString()}`);
}

export function exportUserAdminAuditCsv(tenantId?: string): Promise<string> {
  const params = new URLSearchParams({ format: 'csv', limit: '1000' });
  if (tenantId) params.set('tenant_id', tenantId);
  return apiFetch<string>(`/api/v1/admin/users/audit/export?${params.toString()}`);
}

// ---------------------------------------------------------------------------
// React Query Hooks
// ---------------------------------------------------------------------------

export function useDatasourcesQuery(
  options?: Omit<UseQueryOptions<DatasourcePublic[], Error>, 'queryKey' | 'queryFn'>,
) {
  return useQuery({
    queryKey: adminKeys.datasources(),
    queryFn: listDatasources,
    ...options,
  });
}

export function useDatasourceSnapshotsQuery(
  datasourceId: string | null | undefined,
  schemaName?: string,
  options?: Omit<UseQueryOptions<StoredTableSnapshot[], Error>, 'queryKey' | 'queryFn'>,
) {
  return useQuery({
    queryKey: adminKeys.datasourceSnapshots(datasourceId ?? '', schemaName),
    queryFn: () => listDatasourceSnapshots(datasourceId as string, schemaName),
    enabled: Boolean(datasourceId) && (options?.enabled ?? true),
    ...options,
  });
}

export function useCreateDatasourceMutation(
  options?: UseMutationOptions<DatasourcePublic, Error, DatasourceCreateInput>,
) {
  const queryClient = useQueryClient();
  const userOnSuccess = options?.onSuccess;
  return useMutation({
    ...options,
    mutationFn: createDatasource,
    onSuccess: async (...args) => {
      await queryClient.invalidateQueries({ queryKey: adminKeys.datasources() });
      await userOnSuccess?.(...args);
    },
  });
}

export function useUpdateDatasourceMutation(
  options?: UseMutationOptions<
    DatasourcePublic,
    Error,
    { datasourceId: string; payload: DatasourceUpdateInput }
  >,
) {
  const queryClient = useQueryClient();
  const userOnSuccess = options?.onSuccess;
  return useMutation({
    ...options,
    mutationFn: ({ datasourceId, payload }) => updateDatasource(datasourceId, payload),
    onSuccess: async (...args) => {
      await queryClient.invalidateQueries({ queryKey: adminKeys.datasources() });
      await userOnSuccess?.(...args);
    },
  });
}

export function useDeleteDatasourceMutation(
  options?: UseMutationOptions<DatasourceDeleteResponse, Error, string>,
) {
  const queryClient = useQueryClient();
  const userOnSuccess = options?.onSuccess;
  return useMutation({
    ...options,
    mutationFn: deleteDatasource,
    onSuccess: async (...args) => {
      await queryClient.invalidateQueries({ queryKey: adminKeys.datasources() });
      await userOnSuccess?.(...args);
    },
  });
}

export function useTestDatasourceMutation(
  options?: UseMutationOptions<ConnectionTestResponse, Error, string>,
) {
  return useMutation({
    ...options,
    mutationFn: testDatasource,
  });
}

export function useCrawlDatasourceMutation(
  options?: UseMutationOptions<
    CrawlDatasourceResponse,
    Error,
    { datasourceId: string; schemas: string[] }
  >,
) {
  const queryClient = useQueryClient();
  const userOnSuccess = options?.onSuccess;
  return useMutation({
    ...options,
    mutationFn: ({ datasourceId, schemas }) => crawlDatasource(datasourceId, { schemas }),
    onSuccess: async (...args) => {
      const variables = args[1];
      await queryClient.invalidateQueries({
        queryKey: ['admin', 'datasources', variables.datasourceId, 'snapshots'],
      });
      await userOnSuccess?.(...args);
    },
  });
}

export function useModelsQuery(
  options?: Omit<UseQueryOptions<DomainSummary[], Error>, 'queryKey' | 'queryFn'>,
) {
  return useQuery({
    queryKey: adminKeys.models(),
    queryFn: listModels,
    ...options,
  });
}

export function useModelVersionsQuery(
  domain: string | null | undefined,
  options?: Omit<UseQueryOptions<ModelVersionSummary[], Error>, 'queryKey' | 'queryFn'>,
) {
  return useQuery({
    queryKey: adminKeys.modelVersions(domain ?? ''),
    queryFn: () => listModelVersions(domain as string),
    enabled: Boolean(domain) && (options?.enabled ?? true),
    ...options,
  });
}

export function useValidateModelMutation(
  options?: UseMutationOptions<
    ValidationResult,
    Error,
    { domain: string; payload: ModelBundleValidateInput }
  >,
) {
  return useMutation({
    ...options,
    mutationFn: ({ domain, payload }) => validateModel(domain, payload),
  });
}

export function usePublishModelMutation(
  options?: UseMutationOptions<
    PublishResult,
    Error,
    { domain: string; payload: ModelPublishInput }
  >,
) {
  const queryClient = useQueryClient();
  const userOnSuccess = options?.onSuccess;
  return useMutation({
    ...options,
    mutationFn: ({ domain, payload }) => publishModel(domain, payload),
    onSuccess: async (...args) => {
      const variables = args[1];
      await queryClient.invalidateQueries({ queryKey: adminKeys.models() });
      await queryClient.invalidateQueries({
        queryKey: adminKeys.modelVersions(variables.domain),
      });
      await userOnSuccess?.(...args);
    },
  });
}

export function useAuditLogsQuery(
  params: AuditQueryParams = {},
  options?: Omit<UseQueryOptions<AuditQueryPage, Error>, 'queryKey' | 'queryFn'>,
) {
  return useQuery({
    queryKey: adminKeys.audit(params),
    queryFn: () => queryAuditLogs(params),
    ...options,
  });
}

export function getSystemSettings(): Promise<SystemSettingsSnapshot> {
  return apiFetch<SystemSettingsSnapshot>('/api/v1/admin/system-settings');
}

export function updateSystemSettings(
  payload: SystemSettingsUpdateInput,
): Promise<SystemSettingsSnapshot> {
  return apiFetch<SystemSettingsSnapshot>('/api/v1/admin/system-settings', {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
}

export function testEmbeddingConnection(
  payload: EmbeddingTestInput,
): Promise<EmbeddingTestResponse> {
  return apiFetch<EmbeddingTestResponse>('/api/v1/admin/system-settings/test-embedding', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function querySystemSettingsAudit(limit = 25, offset = 0): Promise<AdminAuditPage> {
  return apiFetch<AdminAuditPage>(
    `/api/v1/admin/system-settings/audit-events?limit=${limit}&offset=${offset}`,
  );
}

export function useSystemSettingsQuery(
  options?: Omit<UseQueryOptions<SystemSettingsSnapshot, Error>, 'queryKey' | 'queryFn'>,
) {
  return useQuery({
    queryKey: adminKeys.systemSettings(),
    queryFn: getSystemSettings,
    ...options,
  });
}

export function useUpdateSystemSettingsMutation(
  options?: UseMutationOptions<SystemSettingsSnapshot, Error, SystemSettingsUpdateInput>,
) {
  const queryClient = useQueryClient();
  const userOnSuccess = options?.onSuccess;
  return useMutation({
    ...options,
    mutationFn: updateSystemSettings,
    onSuccess: async (...args) => {
      queryClient.setQueryData(adminKeys.systemSettings(), args[0]);
      await queryClient.invalidateQueries({ queryKey: ['admin', 'systemSettings', 'audit'] });
      await userOnSuccess?.(...args);
    },
  });
}

export function useTestEmbeddingMutation(
  options?: UseMutationOptions<EmbeddingTestResponse, Error, EmbeddingTestInput>,
) {
  return useMutation({
    ...options,
    mutationFn: testEmbeddingConnection,
  });
}

export function useSystemSettingsAuditQuery(
  limit = 25,
  offset = 0,
  options?: Omit<UseQueryOptions<AdminAuditPage, Error>, 'queryKey' | 'queryFn'>,
) {
  return useQuery({
    queryKey: adminKeys.systemSettingsAudit(limit, offset),
    queryFn: () => querySystemSettingsAudit(limit, offset),
    ...options,
  });
}

// ---------------------------------------------------------------------------
// Revocable MCP JWT Tokens
// ---------------------------------------------------------------------------

export function getMcpTokenOptions(): Promise<McpTokenOptionsResponse> {
  return apiFetch<McpTokenOptionsResponse>('/api/v1/admin/mcp-tokens/options');
}

export function listMcpTokens(params: McpTokensQuery = {}): Promise<McpTokenPage> {
  const qs = new URLSearchParams();
  if (params.tenant_id?.trim()) qs.set('tenant_id', params.tenant_id.trim());
  if (params.status && params.status !== 'all') qs.set('status', params.status);
  if (params.search?.trim()) qs.set('search', params.search.trim());
  if (typeof params.limit === 'number') qs.set('limit', String(params.limit));
  if (typeof params.offset === 'number') qs.set('offset', String(params.offset));
  const query = qs.toString();
  return apiFetch<McpTokenPage>(`/api/v1/admin/mcp-tokens${query ? `?${query}` : ''}`);
}

export function createMcpToken(payload: McpTokenCreateInput): Promise<McpTokenCreateResponse> {
  return apiFetch<McpTokenCreateResponse>('/api/v1/admin/mcp-tokens', {
    method: 'POST',
    body: JSON.stringify(payload),
  });
}

export function revokeMcpToken(tokenId: string): Promise<McpTokenRecord> {
  return apiFetch<McpTokenRecord>(
    `/api/v1/admin/mcp-tokens/${encodeURIComponent(tokenId)}/revoke`,
    {
      method: 'POST',
    },
  );
}

export function useMcpTokenOptionsQuery(
  options?: Omit<UseQueryOptions<McpTokenOptionsResponse, Error>, 'queryKey' | 'queryFn'>,
) {
  return useQuery({
    queryKey: adminKeys.mcpTokenOptions(),
    queryFn: getMcpTokenOptions,
    ...options,
  });
}

export function useMcpTokensQuery(
  params: McpTokensQuery = {},
  options?: Omit<UseQueryOptions<McpTokenPage, Error>, 'queryKey' | 'queryFn'>,
) {
  return useQuery({
    queryKey: adminKeys.mcpTokens(params),
    queryFn: () => listMcpTokens(params),
    ...options,
  });
}

export function useCreateMcpTokenMutation(
  options?: UseMutationOptions<McpTokenCreateResponse, Error, McpTokenCreateInput>,
) {
  const queryClient = useQueryClient();
  const userOnSuccess = options?.onSuccess;
  return useMutation({
    ...options,
    mutationFn: createMcpToken,
    onSuccess: async (...args) => {
      await queryClient.invalidateQueries({ queryKey: ['admin', 'mcpTokens'] });
      await userOnSuccess?.(...args);
    },
  });
}

export function useRevokeMcpTokenMutation(
  options?: UseMutationOptions<McpTokenRecord, Error, string>,
) {
  const queryClient = useQueryClient();
  const userOnSuccess = options?.onSuccess;
  return useMutation({
    ...options,
    mutationFn: revokeMcpToken,
    onSuccess: async (...args) => {
      await queryClient.invalidateQueries({ queryKey: ['admin', 'mcpTokens'] });
      await userOnSuccess?.(...args);
    },
  });
}

// ---------------------------------------------------------------------------
// Drafts, Version Diff, Rollback, Schema Drift & Exploratory Promotion
// ---------------------------------------------------------------------------

export interface ModelVersionDetail extends ModelVersionSummary {
  domain: string;
  tenant_id: string | null;
  files: Record<string, string>;
  compiled_ir: Record<string, unknown>;
}

export interface ModelDraftResult {
  domain: string;
  version_id: string;
  version_num: number;
  status: string;
  checksum_sha256: string;
  validation: ValidationResult;
}

export interface SemanticSectionDiff {
  added: string[];
  removed: string[];
  modified: string[];
}

export interface ModelVersionDiff {
  domain: string;
  from_version: number;
  to_version: number;
  file_diffs: Record<string, string>;
  entities: SemanticSectionDiff;
  metrics: SemanticSectionDiff;
  relationships: SemanticSectionDiff;
  glossary: SemanticSectionDiff;
  verified_queries: SemanticSectionDiff;
}

export interface DriftFinding {
  severity: 'breaking' | 'warning' | 'info';
  kind: string;
  domain: string;
  entity: string;
  table: string;
  column: string | null;
  message: string;
  expected: string | null;
  actual: string | null;
  impacted_assets: string[];
}

export interface DriftReport {
  domains: string[];
  breaking_count: number;
  warning_count: number;
  info_count: number;
  findings: DriftFinding[];
}

export interface ExploratoryCandidate {
  tenant_id: string;
  domain_name: string | null;
  datasource_name: string | null;
  request_fingerprint: string;
  occurrence_count: number;
  distinct_users: number;
  avg_exec_ms: number | null;
  max_exec_ms: number | null;
  last_seen_at: string;
  sample_dsl: Record<string, unknown> | null;
  latest_query_id: string;
}

export interface ExploratoryCandidateListResponse {
  items: ExploratoryCandidate[];
  total: number;
}

export interface PromotionResponse {
  preview: {
    domain: string;
    metric_name: string;
    metric_definition: Record<string, unknown>;
    verified_query_definition: Record<string, unknown> | null;
    snippet_yaml: string;
    validation: ValidationResult;
  };
  draft: ModelDraftResult | null;
}

export function getModelVersion(domain: string, versionNum: number): Promise<ModelVersionDetail> {
  return apiFetch<ModelVersionDetail>(
    `/api/v1/admin/models/${encodeURIComponent(domain)}/versions/${versionNum}`,
  );
}

export function saveModelDraft(
  domain: string,
  payload: ModelPublishInput,
): Promise<ModelDraftResult> {
  return apiFetch<ModelDraftResult>(`/api/v1/admin/models/${encodeURIComponent(domain)}/draft`, {
    method: 'PUT',
    body: JSON.stringify(payload),
  });
}

export function publishModelDraft(domain: string, versionNum: number): Promise<PublishResult> {
  return apiFetch<PublishResult>(
    `/api/v1/admin/models/${encodeURIComponent(domain)}/draft/publish`,
    {
      method: 'POST',
      body: JSON.stringify({ version_num: versionNum }),
    },
  );
}

export function diffModelVersions(
  domain: string,
  fromVersion: number,
  toVersion: number,
): Promise<ModelVersionDiff> {
  return apiFetch<ModelVersionDiff>(
    `/api/v1/admin/models/${encodeURIComponent(domain)}/diff?from=${fromVersion}&to=${toVersion}`,
  );
}

export function rollbackModel(
  domain: string,
  targetVersionNum: number,
  reason?: string,
): Promise<PublishResult> {
  return apiFetch<PublishResult>(
    `/api/v1/admin/models/${encodeURIComponent(domain)}/rollback`,
    {
      method: 'POST',
      body: JSON.stringify({ target_version_num: targetVersionNum, reason: reason ?? null }),
    },
  );
}

export function getDatasourceDrift(datasourceId: string): Promise<DriftReport> {
  return apiFetch<DriftReport>(
    `/api/v1/admin/datasources/${encodeURIComponent(datasourceId)}/drift`,
  );
}

export function getModelDrift(domain: string): Promise<DriftReport> {
  return apiFetch<DriftReport>(`/api/v1/admin/models/${encodeURIComponent(domain)}/drift`);
}

export function listExploratoryCandidates(params: {
  domain_name?: string;
  min_count?: number;
  limit?: number;
} = {}): Promise<ExploratoryCandidateListResponse> {
  const qs = new URLSearchParams();
  if (params.domain_name?.trim()) qs.set('domain_name', params.domain_name.trim());
  if (typeof params.min_count === 'number') qs.set('min_count', String(params.min_count));
  if (typeof params.limit === 'number') qs.set('limit', String(params.limit));
  const query = qs.toString();
  return apiFetch<ExploratoryCandidateListResponse>(
    `/api/v1/admin/audit/exploratory-candidates${query ? `?${query}` : ''}`,
  );
}

export function promoteExploratoryCandidate(
  domain: string,
  payload: {
    sample_dsl: Record<string, unknown>;
    metric_name?: string;
    display_name?: string;
    description?: string;
    question?: string;
    include_verified_query?: boolean;
    save_as_draft?: boolean;
  },
): Promise<PromotionResponse> {
  return apiFetch<PromotionResponse>(
    `/api/v1/admin/models/${encodeURIComponent(domain)}/promote-candidate`,
    {
      method: 'POST',
      body: JSON.stringify(payload),
    },
  );
}
