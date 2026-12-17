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
  type ConnectionTestResponse,
  type DatasourcePublic,
  type DialectName,
  type DomainSummary,
  type ModelVersionSummary,
  type PublishResult,
  type StoredTableSnapshot,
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

export const adminKeys = {
  all: ['admin'] as const,
  datasources: () => ['admin', 'datasources'] as const,
  datasourceSnapshots: (datasourceId: string, schemaName?: string) =>
    ['admin', 'datasources', datasourceId, 'snapshots', schemaName ?? ''] as const,
  models: () => ['admin', 'models'] as const,
  modelVersions: (domain: string) => ['admin', 'models', domain, 'versions'] as const,
  modelExport: (domain: string) => ['admin', 'models', domain, 'export'] as const,
  audit: (params: AuditQueryParams = {}) => ['admin', 'audit', params] as const,
};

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
