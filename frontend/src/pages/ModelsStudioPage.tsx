import { useQuery } from '@tanstack/react-query';
import {
  AlertCircle,
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Download,
  FileCode2,
  FilePlus2,
  History,
  Play,
  Plus,
  Rocket,
  Sparkles,
  Trash2,
  X,
} from 'lucide-react';
import { useEffect, useMemo, useRef, useState, type FormEvent } from 'react';
import { useSearchParams } from 'react-router-dom';
import {
  ModelAssetInspector,
  type InspectorTab,
} from '../components/models/ModelAssetInspector';
import {
  ModelGraphView,
  type ConnectionDraft,
  type SelectedRelationshipKey,
} from '../components/models/ModelGraphView';
import { ScaffoldFromTableModal } from '../components/models/ScaffoldFromTableModal';
import {
  TablesPalette,
  type DraggedTablePayload,
} from '../components/models/TablesPalette';
import {
  YamlCodeEditor,
  type ActiveLineTarget,
} from '../components/models/YamlCodeEditor';
import {
  adminKeys,
  diffModelVersions,
  exportModel,
  getModelDrift,
  publishModelDraft,
  rollbackModel,
  saveModelDraft,
  useDatasourcesQuery,
  useModelsQuery,
  useModelVersionsQuery,
  usePublishModelMutation,
  useValidateModelMutation,
  type DriftReport,
  type ModelVersionDiff,
} from '../lib/adminApi';
import {
  ApiError,
  type PublishResult,
  type ValidationIssue,
  type ValidationResult,
} from '../lib/api';
import { useI18n } from '../lib/i18n';
import {
  createDomainDraftYaml,
  mergeScaffoldedYamlIntoFile,
  normalizeBundlePath,
  parseDomainBundleYaml,
  removeEntityFromBundle,
  removeGlossaryFromBundle,
  removeMetricFromBundle,
  removeRelationshipFromBundle,
  scaffoldEntityYaml,
  suggestRelationshipName,
  updateDomainMetadataInBundle,
  upsertEntityInBundle,
  upsertGlossaryInBundle,
  upsertMetricInBundle,
  upsertRelationshipInBundle,
  type DomainMetadataPatch,
  type EntityPatchInput,
  type GlossaryInput,
  type MetricInput,
  type RelationshipInput,
} from '../lib/yamlParser';

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function extractValidationResultFromError(err: unknown): ValidationResult | null {
  if (!(err instanceof ApiError) || err.errorCode !== 'MODEL_VALIDATION_FAILED') {
    return null;
  }
  const raw = err.raw;
  if (!isRecord(raw) || !Array.isArray(raw.issues)) {
    return null;
  }
  return {
    valid: Boolean(raw.valid),
    error_count: typeof raw.error_count === 'number' ? raw.error_count : raw.issues.length,
    warning_count: typeof raw.warning_count === 'number' ? raw.warning_count : 0,
    issues: raw.issues as ValidationIssue[],
  };
}

function starterContentForPath(filePath: string): string {
  const norm = normalizeBundlePath(filePath);
  if (norm.startsWith('entities/')) {
    return 'entities: []\n';
  }
  if (norm.startsWith('metrics/')) {
    return 'metrics: []\n';
  }
  if (norm === 'glossary.yaml') {
    return 'glossary: []\n';
  }
  if (norm === 'verified_queries.yaml') {
    return 'verified_queries: []\n';
  }
  return '';
}

function triggerFileDownload(filename: string, content: string, mimeType: string): void {
  if (typeof URL.createObjectURL !== 'function') return;
  const blob = new Blob([content], { type: mimeType });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  if (typeof URL.revokeObjectURL === 'function') {
    URL.revokeObjectURL(url);
  }
}

function formatTimestamp(iso: string | null): string {
  if (!iso) return '—';
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return iso;
  return parsed.toISOString().replace('T', ' ').slice(0, 19) + 'Z';
}

export function ModelsStudioPage() {
  const { t } = useI18n();
  const [searchParams] = useSearchParams();
  const datasourceParam = searchParams.get('datasource');

  const modelsQuery = useModelsQuery();
  const datasourcesQuery = useDatasourcesQuery();
  const validateMutation = useValidateModelMutation();
  const publishMutation = usePublishModelMutation();

  const domains = modelsQuery.data ?? [];
  const datasources = datasourcesQuery.data ?? [];

  const contextDatasource = useMemo(
    () => (datasourceParam ? datasources.find((d) => d.id === datasourceParam) ?? null : null),
    [datasources, datasourceParam],
  );

  const [selectedDomain, setSelectedDomain] = useState<string>('');
  const [isDraftMode, setIsDraftMode] = useState<boolean>(false);
  const [files, setFiles] = useState<Record<string, string>>({
    'domain.yaml': createDomainDraftYaml('sales_mart', 'analytics_pg'),
  });
  const [activeFilePath, setActiveFilePath] = useState<string>('domain.yaml');
  const [newFileInput, setNewFileInput] = useState<string>('');
  const [fileError, setFileError] = useState<string | null>(null);

  const [validationResult, setValidationResult] = useState<ValidationResult | null>(null);
  const [diagnosticsExpanded, setDiagnosticsExpanded] = useState<boolean>(false);
  const [publishResult, setPublishResult] = useState<PublishResult | null>(null);
  const [publishError, setPublishError] = useState<string | null>(null);
  const [activeLine, setActiveLine] = useState<ActiveLineTarget | null>(null);
  const lineSeqRef = useRef<number>(0);

  // Visual studio selection & layout state
  const [paletteCollapsed, setPaletteCollapsed] = useState<boolean>(false);
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>('properties');
  const [selectedEntity, setSelectedEntity] = useState<string | null>(null);
  const [selectedRelationship, setSelectedRelationship] =
    useState<SelectedRelationshipKey | null>(null);

  // Hidden-by-default YAML drawer + modals
  const [yamlDrawerOpen, setYamlDrawerOpen] = useState<boolean>(false);
  const [scaffoldOpen, setScaffoldOpen] = useState<boolean>(false);
  const [versionsOpen, setVersionsOpen] = useState<boolean>(false);
  const [versionActionMsg, setVersionActionMsg] = useState<string | null>(null);
  const [versionActionError, setVersionActionError] = useState<string | null>(null);
  const [diffResult, setDiffResult] = useState<ModelVersionDiff | null>(null);
  const [driftReport, setDriftReport] = useState<DriftReport | null>(null);
  const [driftLoading, setDriftLoading] = useState<boolean>(false);

  async function handleSaveDraft() {
    setPublishError(null);
    setVersionActionMsg(null);
    const targetDomain = selectedDomain || draftDomainInput.trim();
    if (!targetDomain) return;
    try {
      const res = await saveModelDraft(targetDomain, { files });
      setVersionActionMsg(`Saved draft v${res.version_num}`);
      await versionsQuery.refetch();
    } catch (err) {
      setPublishError(err instanceof Error ? err.message : 'Failed to save draft');
    }
  }

  async function handleRollback(targetVersionNum: number) {
    if (!selectedDomain) return;
    setVersionActionError(null);
    setVersionActionMsg(null);
    try {
      const res = await rollbackModel(selectedDomain, targetVersionNum);
      setPublishResult(res);
      setVersionActionMsg(`Rolled back to v${res.version_num}`);
      await versionsQuery.refetch();
      await modelsQuery.refetch();
    } catch (err) {
      setVersionActionError(err instanceof Error ? err.message : 'Rollback failed');
    }
  }

  async function handlePublishDraft(versionNum: number) {
    if (!selectedDomain) return;
    setVersionActionError(null);
    setVersionActionMsg(null);
    try {
      const res = await publishModelDraft(selectedDomain, versionNum);
      setPublishResult(res);
      setVersionActionMsg(`Published draft v${versionNum} as v${res.version_num}`);
      await versionsQuery.refetch();
      await modelsQuery.refetch();
    } catch (err) {
      setVersionActionError(err instanceof Error ? err.message : 'Publish draft failed');
    }
  }

  async function handleDiffWithActive(targetVersionNum: number) {
    if (!selectedDomain) return;
    const active = (versionsQuery.data ?? []).find((v) => v.status === 'published');
    if (!active || active.version_num === targetVersionNum) return;
    setVersionActionError(null);
    try {
      const diff = await diffModelVersions(selectedDomain, targetVersionNum, active.version_num);
      setDiffResult(diff);
    } catch (err) {
      setVersionActionError(err instanceof Error ? err.message : 'Diff failed');
    }
  }

  async function handleCheckDrift() {
    if (!selectedDomain || isDraftMode) return;
    setDriftLoading(true);
    try {
      const report = await getModelDrift(selectedDomain);
      setDriftReport(report);
    } catch (err) {
      setPublishError(err instanceof Error ? err.message : 'Drift check failed');
    } finally {
      setDriftLoading(false);
    }
  }
  const [draftModalOpen, setDraftModalOpen] = useState<boolean>(false);
  const [draftDomainInput, setDraftDomainInput] = useState<string>('');
  const [draftDatasourceInput, setDraftDatasourceInput] = useState<string>('');
  const [draftDisplayNameInput, setDraftDisplayNameInput] = useState<string>('');
  const [draftFormError, setDraftFormError] = useState<string | null>(null);

  const initializedRef = useRef<boolean>(false);

  // Initialize default selection once domains (or datasources) finish loading
  useEffect(() => {
    if (initializedRef.current || modelsQuery.isLoading) return;

    if (domains.length > 0) {
      const matchedByDs = datasourceParam
        ? domains.find((d) => d.datasource_id === datasourceParam)
        : undefined;
      const chosen = matchedByDs ?? domains[0];
      setSelectedDomain(chosen.domain);
      setIsDraftMode(false);
      initializedRef.current = true;
      return;
    }

    if (!datasourcesQuery.isLoading) {
      const dsName = contextDatasource?.name ?? datasources[0]?.name ?? 'analytics_pg';
      setSelectedDomain('new_domain');
      setIsDraftMode(true);
      setFiles({
        'domain.yaml': createDomainDraftYaml('new_domain', dsName),
      });
      setActiveFilePath('domain.yaml');
      initializedRef.current = true;
    }
  }, [
    modelsQuery.isLoading,
    datasourcesQuery.isLoading,
    domains,
    datasources,
    datasourceParam,
    contextDatasource,
  ]);

  const exportQuery = useQuery({
    queryKey: adminKeys.modelExport(selectedDomain),
    queryFn: () => exportModel(selectedDomain),
    enabled: Boolean(selectedDomain) && !isDraftMode,
  });

  // Load exported bundle into editor state whenever a published domain export completes
  const lastLoadedExportRef = useRef<string>('');
  useEffect(() => {
    if (isDraftMode || !exportQuery.data) return;
    const bundleFiles = exportQuery.data.files ?? {};
    const keys = Object.keys(bundleFiles);
    if (keys.length === 0) return;

    const sig = `${selectedDomain}:${JSON.stringify(keys)}:${String(exportQuery.data.checksum_sha256 ?? '')}`;
    if (lastLoadedExportRef.current === sig) return;
    lastLoadedExportRef.current = sig;

    setFiles(bundleFiles);
    setActiveFilePath('domain.yaml' in bundleFiles ? 'domain.yaml' : keys[0]);
    setValidationResult(null);
    setDiagnosticsExpanded(false);
    setPublishResult(null);
    setPublishError(null);
    setActiveLine(null);
    setSelectedEntity(null);
    setSelectedRelationship(null);
  }, [exportQuery.data, isDraftMode, selectedDomain]);

  const versionsQuery = useModelVersionsQuery(
    selectedDomain,
    { enabled: versionsOpen && Boolean(selectedDomain) && !isDraftMode },
  );

  const preview = useMemo(() => parseDomainBundleYaml(files), [files]);
  const effectiveDomain = preview.domain || selectedDomain || 'new_domain';
  const fileNames = useMemo(
    () =>
      Object.keys(files).sort((a, b) => {
        if (a === 'domain.yaml') return -1;
        if (b === 'domain.yaml') return 1;
        return a.localeCompare(b);
      }),
    [files],
  );

  const existingPhysicalTables = useMemo(() => {
    const set = new Set<string>();
    for (const ent of preview.entities) {
      if (ent.physicalTable) set.add(ent.physicalTable);
    }
    return set;
  }, [preview.entities]);

  const activeContent = files[activeFilePath] ?? '';

  function resetFeedbackBanners() {
    setValidationResult(null);
    setDiagnosticsExpanded(false);
    setPublishResult(null);
    setPublishError(null);
  }

  function applyBundleMutation(updater: (prev: Record<string, string>) => Record<string, string>) {
    setFiles((prev) => updater(prev));
    resetFeedbackBanners();
  }

  function handleSelectDomain(domainName: string) {
    if (!domainName) return;
    lastLoadedExportRef.current = '';
    setSelectedDomain(domainName);
    setIsDraftMode(false);
    resetFeedbackBanners();
    setActiveLine(null);
    setSelectedEntity(null);
    setSelectedRelationship(null);
  }

  function handleOpenDraftModal() {
    setDraftDomainInput('');
    setDraftDatasourceInput(contextDatasource?.name ?? datasources[0]?.name ?? '');
    setDraftDisplayNameInput('');
    setDraftFormError(null);
    setDraftModalOpen(true);
  }

  function handleCreateDraft(e: FormEvent) {
    e.preventDefault();
    const dom = draftDomainInput.trim();
    const ds = draftDatasourceInput.trim();
    if (!dom || !ds) {
      setDraftFormError(t('models.newDraftValidation'));
      return;
    }
    const yamlText = createDomainDraftYaml(dom, ds, draftDisplayNameInput);
    lastLoadedExportRef.current = '';
    setSelectedDomain(dom);
    setIsDraftMode(true);
    setFiles({ 'domain.yaml': yamlText });
    setActiveFilePath('domain.yaml');
    resetFeedbackBanners();
    setActiveLine(null);
    setSelectedEntity(null);
    setSelectedRelationship(null);
    setDraftModalOpen(false);
  }

  function handleUpdateActiveFile(nextValue: string) {
    setFiles((prev) => ({
      ...prev,
      [activeFilePath]: nextValue,
    }));
  }

  function handleAddFile(e: FormEvent) {
    e.preventDefault();
    setFileError(null);
    let cleaned = normalizeBundlePath(newFileInput);
    if (!cleaned) {
      setFileError(t('models.filePathExists'));
      return;
    }
    if (!cleaned.endsWith('.yaml') && !cleaned.endsWith('.yml')) {
      cleaned = `${cleaned}.yaml`;
    }
    if (cleaned in files) {
      setFileError(t('models.filePathExists'));
      return;
    }
    setFiles((prev) => ({
      ...prev,
      [cleaned]: starterContentForPath(cleaned),
    }));
    setActiveFilePath(cleaned);
    setNewFileInput('');
  }

  function handleDeleteFile(filePath: string) {
    setFileError(null);
    if (fileNames.length <= 1) {
      setFileError(t('models.cannotDeleteOnlyFile'));
      return;
    }
    setFiles((prev) => {
      const next = { ...prev };
      delete next[filePath];
      return next;
    });
    if (activeFilePath === filePath) {
      const remaining = fileNames.filter((name) => name !== filePath);
      setActiveFilePath(remaining[0] ?? 'domain.yaml');
    }
  }

  async function handleValidate() {
    setPublishError(null);
    try {
      const res = await validateMutation.mutateAsync({
        domain: effectiveDomain,
        payload: { files },
      });
      setValidationResult(res);
      setDiagnosticsExpanded(res.issues.length > 0);
    } catch (err) {
      const extracted = extractValidationResultFromError(err);
      if (extracted) {
        setValidationResult(extracted);
        setDiagnosticsExpanded(extracted.issues.length > 0);
      } else if (err instanceof ApiError) {
        setPublishError(`${err.errorCode}: ${err.message}`);
      } else if (err instanceof Error) {
        setPublishError(err.message);
      }
    }
  }

  async function handlePublish() {
    setPublishError(null);
    setPublishResult(null);
    try {
      const res = await publishMutation.mutateAsync({
        domain: effectiveDomain,
        payload: { files },
      });
      setPublishResult(res);
      setSelectedDomain(res.domain);
      setIsDraftMode(false);
    } catch (err) {
      const extracted = extractValidationResultFromError(err);
      if (extracted) {
        setValidationResult(extracted);
        setDiagnosticsExpanded(extracted.issues.length > 0);
        setPublishError(
          `${t('models.publishFailedTitle')}: ${extracted.error_count} ${t('models.errorsCount')}`,
        );
      } else if (err instanceof ApiError) {
        setPublishError(`${err.errorCode}: ${err.message}`);
      } else if (err instanceof Error) {
        setPublishError(err.message);
      }
    }
  }

  function handleExportYaml() {
    const keys = Object.keys(files);
    if (keys.length === 0) return;
    if (keys.length === 1) {
      const onlyKey = keys[0];
      const downloadName =
        onlyKey === 'domain.yaml' ? `${effectiveDomain}.yaml` : onlyKey.replace(/\//g, '_');
      triggerFileDownload(downloadName, files[onlyKey], 'text/yaml;charset=utf-8');
      return;
    }
    const payload = JSON.stringify(
      {
        domain: effectiveDomain,
        files,
      },
      null,
      2,
    );
    triggerFileDownload(
      `${effectiveDomain}-bundle.json`,
      payload,
      'application/json;charset=utf-8',
    );
  }

  function handleOpenYamlAtIssue(issue: ValidationIssue) {
    const rawTarget = issue.file_path ? normalizeBundlePath(issue.file_path) : 'domain.yaml';
    const targetFile = rawTarget in files ? rawTarget : activeFilePath;
    if (targetFile !== activeFilePath) {
      setActiveFilePath(targetFile);
    }
    lineSeqRef.current += 1;
    setActiveLine({
      filePath: targetFile,
      line: issue.line ?? 1,
      seq: lineSeqRef.current,
    });
    setYamlDrawerOpen(true);
  }

  function handleFocusIssue(issue: ValidationIssue) {
    const assetId = issue.asset_id?.trim();
    if (assetId) {
      const matchedEntity = preview.entities.find((e) => e.name === assetId);
      if (matchedEntity) {
        setSelectedRelationship(null);
        setSelectedEntity(matchedEntity.name);
        setInspectorTab('properties');
        return;
      }
      const matchedMetric = preview.metrics.find((m) => m.name === assetId);
      if (matchedMetric) {
        setInspectorTab('metrics');
        return;
      }
    }
    handleOpenYamlAtIssue(issue);
  }

  function handleApplyScaffold({
    yaml: scaffoldedYaml,
    mode,
    targetFilePath,
    entityName,
  }: {
    yaml: string;
    mode: 'replace' | 'merge';
    targetFilePath: string;
    datasourceName: string;
    datasourceId: string;
    entityName: string;
  }) {
    const normTarget = normalizeBundlePath(targetFilePath) || 'domain.yaml';
    setFiles((prev) => {
      const existing = prev[normTarget] ?? '';
      const nextContent =
        mode === 'merge' && existing.trim()
          ? mergeScaffoldedYamlIntoFile(existing, scaffoldedYaml, normTarget)
          : scaffoldedYaml;
      return {
        ...prev,
        [normTarget]: nextContent,
      };
    });
    setActiveFilePath(normTarget);
    resetFeedbackBanners();
    setSelectedRelationship(null);
    setSelectedEntity(entityName);
    setInspectorTab('properties');
  }

  function handleAddTableFromPalette(payload: DraggedTablePayload): string | null {
    const existingNames = new Set(preview.entities.map((e) => e.name));
    let candidate = payload.snapshot.table_name;
    let suffix = 2;
    while (existingNames.has(candidate)) {
      candidate = `${payload.snapshot.table_name}_${suffix}`;
      suffix += 1;
    }

    const scaffoldedYaml = scaffoldEntityYaml({
      domain: effectiveDomain,
      datasourceName: preview.datasource || payload.datasourceName,
      snapshot: payload.snapshot,
      entityName: candidate,
    });

    const targetPath = 'domain.yaml' in files ? 'domain.yaml' : activeFilePath || 'domain.yaml';
    setFiles((prev) => {
      const existing = prev[targetPath] ?? '';
      const nextContent = existing.trim()
        ? mergeScaffoldedYamlIntoFile(existing, scaffoldedYaml, targetPath)
        : scaffoldedYaml;
      return {
        ...prev,
        [targetPath]: nextContent,
      };
    });
    resetFeedbackBanners();
    setSelectedRelationship(null);
    setSelectedEntity(candidate);
    setInspectorTab('properties');
    return candidate;
  }

  function handleCreateRelationshipFromDrag(draft: ConnectionDraft) {
    const sourceEnt = preview.entities.find((e) => e.name === draft.sourceEntity);
    if (!sourceEnt) return;
    const targetEnt = preview.entities.find((e) => e.name === draft.targetEntity);

    const tgtCol =
      draft.targetColumn ||
      targetEnt?.primaryKey ||
      targetEnt?.dimensions[0]?.name ||
      'id';
    const srcCol =
      draft.sourceColumn ||
      sourceEnt.dimensions.find((d) => d.name === tgtCol)?.name ||
      sourceEnt.dimensions.find((d) => d.name === `${draft.targetEntity}_id`)?.name ||
      sourceEnt.primaryKey ||
      sourceEnt.dimensions[0]?.name ||
      tgtCol;

    const relName = suggestRelationshipName(sourceEnt, draft.targetEntity);
    const joinOn = `${draft.sourceEntity}.${srcCol} = ${draft.targetEntity}.${tgtCol}`;

    applyBundleMutation((prev) =>
      upsertRelationshipInBundle(prev, draft.sourceEntity, null, {
        name: relName,
        targetEntity: draft.targetEntity,
        cardinality: 'many_to_one',
        joinOn,
        joinType: 'left',
        isDefault: false,
      }),
    );

    setSelectedEntity(draft.sourceEntity);
    setSelectedRelationship({
      sourceEntity: draft.sourceEntity,
      targetEntity: draft.targetEntity,
      name: relName,
    });
    setInspectorTab('properties');
  }

  function handleUpdateDomainMeta(patch: DomainMetadataPatch) {
    applyBundleMutation((prev) => updateDomainMetadataInBundle(prev, patch));
  }

  function handleUpdateEntity(entityName: string, patch: EntityPatchInput) {
    applyBundleMutation((prev) => upsertEntityInBundle(prev, entityName, patch));
  }

  function handleRemoveEntity(entityName: string) {
    applyBundleMutation((prev) => removeEntityFromBundle(prev, entityName));
    if (selectedEntity === entityName) {
      setSelectedEntity(null);
    }
    if (
      selectedRelationship &&
      (selectedRelationship.sourceEntity === entityName ||
        selectedRelationship.targetEntity === entityName)
    ) {
      setSelectedRelationship(null);
    }
  }

  function handleSaveRelationship(
    sourceEntity: string,
    originalMatch: { name: string; targetEntity: string } | null,
    input: RelationshipInput,
  ) {
    applyBundleMutation((prev) =>
      upsertRelationshipInBundle(prev, sourceEntity, originalMatch, input),
    );
    setSelectedRelationship({
      sourceEntity,
      targetEntity: input.targetEntity,
      name: input.name,
    });
  }

  function handleRemoveRelationship(
    sourceEntity: string,
    relName: string,
    targetEntity: string,
  ) {
    applyBundleMutation((prev) =>
      removeRelationshipFromBundle(prev, sourceEntity, relName, targetEntity),
    );
    setSelectedRelationship(null);
    setSelectedEntity(sourceEntity);
  }

  function handleSaveMetric(originalName: string | null, input: MetricInput) {
    applyBundleMutation((prev) => upsertMetricInBundle(prev, originalName, input));
  }

  function handleRemoveMetric(metricName: string) {
    applyBundleMutation((prev) => removeMetricFromBundle(prev, metricName));
  }

  function handleSaveGlossary(originalTerm: string | null, input: GlossaryInput) {
    applyBundleMutation((prev) => upsertGlossaryInBundle(prev, originalTerm, input));
  }

  function handleRemoveGlossary(term: string) {
    applyBundleMutation((prev) => removeGlossaryFromBundle(prev, term));
  }

  return (
    <div className="space-y-3.5">
      {/* Header & Domain Toolbar */}
      <div className="flex flex-col lg:flex-row lg:items-center lg:justify-between gap-3">
        <div>
          <h2 className="text-xl font-bold tracking-tight">{t('models.title')}</h2>
          <p className="mt-1 text-sm text-[var(--sl-ink-muted)]">{t('models.subtitle')}</p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {/* Domain Selector */}
          <div className="flex items-center gap-1.5">
            <label
              htmlFor="domain-selector"
              className="text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]"
            >
              {t('models.domainLabel')}
            </label>
            <select
              id="domain-selector"
              aria-label={t('models.domainLabel')}
              value={isDraftMode ? '' : selectedDomain}
              onChange={(e) => handleSelectDomain(e.target.value)}
              className="px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs font-mono text-[var(--sl-ink)] min-w-[160px]"
            >
              {isDraftMode && (
                <option value="">
                  {effectiveDomain} (draft)
                </option>
              )}
              {!isDraftMode && domains.length === 0 && (
                <option value="">{t('models.selectDomainPlaceholder')}</option>
              )}
              {domains.map((dom) => (
                <option key={dom.domain} value={dom.domain}>
                  {dom.domain}
                  {dom.version_num ? ` (v${dom.version_num})` : ''}
                </option>
              ))}
            </select>
          </div>

          <button
            type="button"
            onClick={handleOpenDraftModal}
            className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] hover:border-[var(--sl-accent)] text-xs font-medium text-[var(--sl-ink)] transition-colors"
          >
            <Plus className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
            <span>{t('models.newDraftButton')}</span>
          </button>

          <button
            type="button"
            onClick={() => setScaffoldOpen(true)}
            className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md border border-[var(--sl-accent)] bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] hover:bg-[var(--sl-accent)] hover:text-white dark:hover:text-[#0C1014] text-xs font-semibold transition-colors"
          >
            <Sparkles className="w-3.5 h-3.5" />
            <span>{t('models.scaffoldButton')}</span>
          </button>

          <button
            type="button"
            onClick={() => void handleValidate()}
            disabled={validateMutation.isPending}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] hover:border-[var(--sl-accent)] text-xs font-semibold text-[var(--sl-ink)] transition-colors disabled:opacity-60"
          >
            <Play className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
            <span>
              {validateMutation.isPending
                ? t('models.validatingButton')
                : t('models.validateButton')}
            </span>
          </button>

          <button
            type="button"
            onClick={() => void handleSaveDraft()}
            disabled={!selectedDomain}
            className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] hover:border-[var(--sl-accent)] text-xs font-medium text-[var(--sl-ink)] transition-colors disabled:opacity-50"
          >
            <span>Save Draft</span>
          </button>

          <button
            type="button"
            onClick={() => void handleCheckDrift()}
            disabled={isDraftMode || !selectedDomain || driftLoading}
            className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] hover:border-[var(--sl-amber)] text-xs font-medium text-[var(--sl-ink)] transition-colors disabled:opacity-50"
          >
            <span>{driftLoading ? 'Checking…' : 'Check Drift'}</span>
          </button>

          <button
            type="button"
            onClick={() => void handlePublish()}
            disabled={publishMutation.isPending}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md bg-[var(--sl-accent)] hover:bg-[var(--sl-accent-hover)] text-white dark:text-[#0C1014] text-xs font-semibold transition-colors disabled:opacity-60"
          >
            <Rocket className="w-3.5 h-3.5" />
            <span>
              {publishMutation.isPending
                ? t('models.publishingButton')
                : t('models.publishButton')}
            </span>
          </button>

          <button
            type="button"
            onClick={handleExportYaml}
            className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] hover:border-[var(--sl-accent)] text-xs font-medium text-[var(--sl-ink)] transition-colors"
          >
            <Download className="w-3.5 h-3.5" />
            <span>{t('models.exportButton')}</span>
          </button>

          <button
            type="button"
            onClick={() => setVersionsOpen(true)}
            disabled={isDraftMode || !selectedDomain}
            className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] hover:border-[var(--sl-accent)] text-xs font-medium text-[var(--sl-ink)] transition-colors disabled:opacity-50"
          >
            <History className="w-3.5 h-3.5" />
            <span>{t('models.versionsButton')}</span>
          </button>

          <button
            type="button"
            data-testid="toggle-yaml-drawer-btn"
            onClick={() => setYamlDrawerOpen((prev) => !prev)}
            className={`inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md border text-xs font-mono transition-colors ${
              yamlDrawerOpen
                ? 'border-[var(--sl-accent)] bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] font-semibold'
                : 'border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)] hover:border-[var(--sl-accent)]'
            }`}
          >
            <FileCode2 className="w-3.5 h-3.5" />
            <span>{t('models.yamlDrawerToggle')}</span>
          </button>
        </div>
      </div>

      {/* URL ?datasource=<id> Context Banner */}
      {contextDatasource && (
        <div
          data-testid="datasource-context-banner"
          className="flex flex-wrap items-center justify-between gap-2 px-3.5 py-2 rounded-md border border-[var(--sl-accent)]/30 bg-[var(--sl-accent-soft)] text-xs font-mono text-[var(--sl-accent)]"
        >
          <span>
            {t('models.datasourceContextBanner')} <strong>{contextDatasource.name}</strong> (
            {contextDatasource.dialect})
          </span>
          <button
            type="button"
            onClick={() => setScaffoldOpen(true)}
            className="underline font-semibold hover:opacity-80"
          >
            {t('models.scaffoldButton')}
          </button>
        </div>
      )}

      {/* Load Error */}
      {exportQuery.error && !isDraftMode && (
        <div
          role="alert"
          className="flex items-center gap-2 px-3.5 py-2.5 rounded-md border border-[var(--sl-crimson)]/35 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] text-xs font-mono"
        >
          <AlertCircle className="w-4 h-4 shrink-0" />
          <span>
            {t('models.loadBundleError')}:{' '}
            {exportQuery.error instanceof ApiError
              ? `${exportQuery.error.errorCode}: ${exportQuery.error.message}`
              : exportQuery.error.message}
          </span>
        </div>
      )}

      {/* Publish Result + Non-Fatal Embedding Warning Callout */}
      {driftReport && (
        <div
          className={`rounded-lg border px-4 py-2.5 text-xs font-mono flex items-start justify-between gap-3 ${
            driftReport.breaking_count > 0
              ? 'border-[var(--sl-crimson)]/40 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)]'
              : driftReport.warning_count > 0
                ? 'border-[var(--sl-amber)]/40 bg-[var(--sl-amber-soft)] text-[var(--sl-amber)]'
                : 'border-[var(--sl-emerald)]/40 bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)]'
          }`}
        >
          <div>
            Schema Drift: {driftReport.breaking_count} breaking · {driftReport.warning_count} warnings · {driftReport.info_count} info
            {driftReport.findings.slice(0, 3).map((f, idx) => (
              <div key={idx} className="mt-0.5 text-[11px] opacity-90">
                [{f.severity}] {f.entity}{f.column ? `.${f.column}` : ''}: {f.message}
              </div>
            ))}
          </div>
          <button type="button" onClick={() => setDriftReport(null)} className="shrink-0 opacity-75 hover:opacity-100">
            <X className="w-3.5 h-3.5" />
          </button>
        </div>
      )}
      {versionActionMsg && !versionsOpen && (
        <div className="rounded-lg border border-[var(--sl-emerald)]/40 bg-[var(--sl-emerald-soft)] px-4 py-2 text-xs font-mono text-[var(--sl-emerald)]">
          {versionActionMsg}
        </div>
      )}
      {publishResult && (
        <div className="space-y-2">
          <div
            data-testid="publish-result-banner"
            className="flex flex-wrap items-center justify-between gap-3 px-4 py-2.5 rounded-md border border-[var(--sl-emerald)]/35 bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)] text-xs font-mono"
          >
            <div className="flex items-center gap-2 font-semibold">
              <CheckCircle2 className="w-4 h-4 shrink-0" />
              <span>{t('models.publishSuccessTitle')}</span>
              <span>· {publishResult.domain}</span>
            </div>
            <div className="flex flex-wrap items-center gap-3">
              <span>
                {t('models.versionLabel')}: <strong>v{publishResult.version_num}</strong>
              </span>
              <span>
                {t('models.assetsIndexedLabel')}:{' '}
                <strong>{publishResult.assets_indexed}</strong>
              </span>
              <span title={publishResult.checksum_sha256}>
                {t('models.checksumLabel')}:{' '}
                <strong>{publishResult.checksum_sha256.slice(0, 12)}</strong>
              </span>
            </div>
          </div>

          {publishResult.warnings.length > 0 && (
            <div
              data-testid="embedding-warning-callout"
              role="status"
              className="flex items-start gap-2.5 px-4 py-2.5 rounded-md border border-[var(--sl-amber)]/40 bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] text-xs"
            >
              <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
              <div className="space-y-1">
                <div className="font-semibold font-mono">{t('models.embeddingWarningTitle')}</div>
                <ul className="list-disc pl-4 space-y-0.5 font-mono text-[11px]">
                  {publishResult.warnings.map((warn, idx) => (
                    <li key={idx}>{warn}</li>
                  ))}
                </ul>
              </div>
            </div>
          )}
        </div>
      )}

      {/* Publish Error */}
      {publishError && (
        <div
          role="alert"
          data-testid="publish-error-banner"
          className="flex items-center gap-2 px-4 py-2.5 rounded-md border border-[var(--sl-crimson)]/35 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] text-xs font-mono"
        >
          <AlertCircle className="w-4 h-4 shrink-0" />
          <span>{publishError}</span>
        </div>
      )}

      {/* Visual-First 3-Zone Studio: Tables Palette (Left) + Interactive Graph (Center) + Inspector (Right) */}
      <div className="flex flex-col xl:flex-row gap-3.5 items-stretch">
        <div className={paletteCollapsed ? 'xl:w-11 shrink-0' : 'w-full xl:w-64 shrink-0'}>
          <TablesPalette
            datasources={datasources}
            domainDatasourceName={preview.datasource}
            contextDatasourceId={datasourceParam}
            existingPhysicalTables={existingPhysicalTables}
            collapsed={paletteCollapsed}
            onToggleCollapse={() => setPaletteCollapsed((prev) => !prev)}
            onAddTable={(payload) => {
              handleAddTableFromPalette(payload);
            }}
          />
        </div>

        {/* Center Interactive Drag-and-Drop Graph Canvas */}
        <div className="flex-1 min-w-0 sl-card rounded-lg overflow-hidden flex flex-col">
          <div className="px-3.5 py-2 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex items-center justify-between gap-2">
            <div className="flex items-center gap-2 min-w-0">
              <span className="font-mono text-xs font-bold text-[var(--sl-ink)] truncate">
                {preview.displayName || effectiveDomain}
              </span>
              {preview.datasource && (
                <span className="font-mono text-[10px] px-2 py-0.5 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)] text-[var(--sl-ink-muted)] truncate max-w-[160px]">
                  ds: {preview.datasource}
                </span>
              )}
            </div>

            {(selectedEntity || selectedRelationship) && (
              <div className="text-[11px] font-mono text-[var(--sl-ink-muted)] truncate">
                {selectedRelationship ? (
                  <span>
                    {selectedRelationship.sourceEntity} → {selectedRelationship.targetEntity} (
                    <strong className="text-[var(--sl-accent)]">{selectedRelationship.name}</strong>)
                  </span>
                ) : (
                  <span>
                    Entity: <strong className="text-[var(--sl-accent)]">{selectedEntity}</strong>
                  </span>
                )}
              </div>
            )}
          </div>

          {(modelsQuery.isLoading || (exportQuery.isLoading && !isDraftMode)) ? (
            <div className="h-[580px] flex items-center justify-center text-xs font-mono text-[var(--sl-ink-subtle)]">
              {t('models.loadingBundle')}
            </div>
          ) : (
            <ModelGraphView
              preview={preview}
              selectedEntity={selectedEntity}
              selectedRelationship={selectedRelationship}
              onSelectEntity={(entName) => {
                setSelectedRelationship(null);
                setSelectedEntity(entName);
                setInspectorTab('properties');
              }}
              onSelectRelationship={(rel) => {
                setSelectedEntity(rel.sourceEntity);
                setSelectedRelationship(rel);
                setInspectorTab('properties');
              }}
              onClearSelection={() => {
                setSelectedRelationship(null);
                setSelectedEntity(null);
              }}
              onCreateRelationship={handleCreateRelationshipFromDrag}
              onDropTable={handleAddTableFromPalette}
            />
          )}
        </div>

        {/* Right Contextual Visual Editor & Asset Inspector */}
        <div className="w-full xl:w-[370px] shrink-0 sl-card rounded-lg overflow-hidden">
          <ModelAssetInspector
            preview={preview}
            datasources={datasources}
            selectedEntity={selectedEntity}
            selectedRelationship={selectedRelationship}
            activeTab={inspectorTab}
            onTabChange={setInspectorTab}
            onSelectEntity={(entName) => {
              setSelectedRelationship(null);
              setSelectedEntity(entName);
            }}
            onSelectRelationship={(rel) => setSelectedRelationship(rel)}
            onUpdateDomainMeta={handleUpdateDomainMeta}
            onUpdateEntity={handleUpdateEntity}
            onRemoveEntity={handleRemoveEntity}
            onSaveRelationship={handleSaveRelationship}
            onRemoveRelationship={handleRemoveRelationship}
            onSaveMetric={handleSaveMetric}
            onRemoveMetric={handleRemoveMetric}
            onSaveGlossary={handleSaveGlossary}
            onRemoveGlossary={handleRemoveGlossary}
            onOpenYamlDrawer={() => setYamlDrawerOpen(true)}
          />
        </div>
      </div>

      {/* Compact Collapsible Validation Status & Diagnostics Bar */}
      <div
        data-testid="validation-diagnostics-panel"
        className="sl-card rounded-lg overflow-hidden"
      >
        <div className="px-4 py-2.5 bg-[var(--sl-surface-elevated)] flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-3">
            <span className="text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
              {t('models.diagnosticsHeading')}
            </span>

            {validationResult ? (
              <div className="flex items-center gap-2 font-mono text-xs">
                <span
                  data-testid="validation-status-badge"
                  className={`inline-flex items-center gap-1 px-2 py-0.5 rounded border text-[11px] font-semibold ${
                    validationResult.valid
                      ? 'border-[var(--sl-emerald)]/30 bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)]'
                      : 'border-[var(--sl-crimson)]/35 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)]'
                  }`}
                >
                  {validationResult.valid ? (
                    <CheckCircle2 className="w-3 h-3" />
                  ) : (
                    <AlertCircle className="w-3 h-3" />
                  )}
                  <span>
                    {validationResult.valid
                      ? t('models.validationValid')
                      : t('models.validationInvalid')}
                  </span>
                </span>
                <span className="text-[11px] text-[var(--sl-ink-muted)]">
                  {validationResult.error_count} {t('models.errorsCount')} ·{' '}
                  {validationResult.warning_count} {t('models.warningsCount')}
                </span>
              </div>
            ) : (
              <span className="font-mono text-[11px] text-[var(--sl-ink-subtle)]">
                {t('models.validationNotRun')}
              </span>
            )}
          </div>

          {validationResult && validationResult.issues.length > 0 && (
            <button
              type="button"
              onClick={() => setDiagnosticsExpanded((prev) => !prev)}
              className="inline-flex items-center gap-1 text-[11px] font-mono text-[var(--sl-accent)] hover:underline"
            >
              {diagnosticsExpanded ? (
                <ChevronUp className="w-3.5 h-3.5" />
              ) : (
                <ChevronDown className="w-3.5 h-3.5" />
              )}
              <span>
                {diagnosticsExpanded ? t('models.hideIssues') : t('models.showIssues')} (
                {validationResult.issues.length})
              </span>
            </button>
          )}
        </div>

        {validationResult && validationResult.issues.length === 0 && (
          <div className="px-4 py-2 border-t border-[var(--sl-border)] text-xs font-mono text-[var(--sl-emerald)]">
            {t('models.noIssues')}
          </div>
        )}

        {validationResult && diagnosticsExpanded && validationResult.issues.length > 0 && (
          <div className="p-3 border-t border-[var(--sl-border)] max-h-52 overflow-y-auto space-y-1.5 bg-[var(--sl-surface)]">
            {validationResult.issues.map((issue, idx) => {
              const fileLabel = issue.file_path ?? 'domain.yaml';
              const lineLabel = issue.line ?? 1;
              const isError = issue.severity === 'ERROR';
              return (
                <div
                  key={`${issue.rule_id}-${fileLabel}-${lineLabel}-${idx}`}
                  data-testid={`diagnostic-issue-${idx}`}
                  className={`flex flex-col sm:flex-row sm:items-center justify-between gap-2 px-3 py-2 rounded border text-xs ${
                    isError
                      ? 'border-[var(--sl-crimson)]/30 bg-[var(--sl-crimson-soft)]/50'
                      : 'border-[var(--sl-amber)]/30 bg-[var(--sl-amber-soft)]/50'
                  }`}
                >
                  <button
                    type="button"
                    onClick={() => handleFocusIssue(issue)}
                    className="flex-1 text-left"
                  >
                    <div
                      className={`font-mono text-[11px] font-semibold ${
                        isError ? 'text-[var(--sl-crimson)]' : 'text-[var(--sl-amber)]'
                      }`}
                    >
                      [{issue.severity}] {issue.rule_id} ({fileLabel}:{lineLabel})
                    </div>
                    <div className="mt-0.5 text-[var(--sl-ink)]">{issue.message}</div>
                    {issue.remediation && (
                      <div className="mt-0.5 text-[11px] text-[var(--sl-ink-muted)]">
                        {issue.remediation}
                      </div>
                    )}
                  </button>

                  <button
                    type="button"
                    data-testid={`diagnostic-yaml-jump-${idx}`}
                    onClick={() => handleOpenYamlAtIssue(issue)}
                    className="shrink-0 inline-flex items-center gap-1 px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] font-mono text-[10px] text-[var(--sl-accent)]"
                  >
                    <FileCode2 className="w-3 h-3" />
                    <span>{t('models.jumpToLine')}</span>
                  </button>
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* Optional Slide-Over YAML Source Drawer (Hidden by Default) */}
      {yamlDrawerOpen && (
        <div
          className="fixed inset-0 z-50 flex justify-end bg-black/45 backdrop-blur-[1px]"
          onClick={(e) => {
            if (e.target === e.currentTarget) setYamlDrawerOpen(false);
          }}
        >
          <div
            role="dialog"
            aria-modal="true"
            aria-label={t('models.yamlDrawerTitle')}
            data-testid="yaml-source-drawer"
            className="w-full max-w-3xl h-full bg-[var(--sl-surface)] border-l border-[var(--sl-border-strong)] shadow-2xl flex flex-col"
          >
            <div className="px-4 py-3 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <FileCode2 className="w-4 h-4 text-[var(--sl-accent)]" />
                <div>
                  <h3 className="text-sm font-bold">{t('models.yamlDrawerTitle')}</h3>
                  <p className="text-[11px] text-[var(--sl-ink-muted)]">
                    {t('models.yamlDrawerSubtitle')}
                  </p>
                </div>
              </div>
              <button
                type="button"
                onClick={() => setYamlDrawerOpen(false)}
                aria-label={t('common.close')}
                className="p-1.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            {/* File Tabs & Add File Bar */}
            <div className="px-3.5 py-2.5 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] space-y-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
                  <span>{t('models.filesHeading')}</span>
                </div>

                <form onSubmit={handleAddFile} className="flex items-center gap-1.5">
                  <input
                    type="text"
                    aria-label={t('models.addFilePlaceholder')}
                    value={newFileInput}
                    onChange={(e) => setNewFileInput(e.target.value)}
                    placeholder={t('models.addFilePlaceholder')}
                    className="px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-[11px] font-mono text-[var(--sl-ink)] w-44"
                  />
                  <button
                    type="submit"
                    className="inline-flex items-center gap-1 px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] text-[11px] font-medium text-[var(--sl-ink)]"
                  >
                    <FilePlus2 className="w-3 h-3 text-[var(--sl-accent)]" />
                    <span>{t('models.addFileButton')}</span>
                  </button>
                </form>
              </div>

              {fileError && (
                <div className="text-[11px] font-mono text-[var(--sl-crimson)]">{fileError}</div>
              )}

              <div className="flex flex-wrap items-center gap-1.5" role="tablist">
                {fileNames.map((filePath) => {
                  const isActive = activeFilePath === filePath;
                  const fileIssueCount =
                    validationResult?.issues.filter((iss) => {
                      const normIss = iss.file_path
                        ? normalizeBundlePath(iss.file_path)
                        : 'domain.yaml';
                      return normIss === normalizeBundlePath(filePath);
                    }).length ?? 0;

                  return (
                    <div
                      key={filePath}
                      className={`inline-flex items-center rounded border text-xs font-mono transition-colors ${
                        isActive
                          ? 'border-[var(--sl-accent)] bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] font-semibold'
                          : 'border-[var(--sl-border)] bg-[var(--sl-bg)] text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]'
                      }`}
                    >
                      <button
                        type="button"
                        role="tab"
                        aria-selected={isActive}
                        onClick={() => setActiveFilePath(filePath)}
                        className="px-2.5 py-1 flex items-center gap-1.5"
                      >
                        <span>{filePath}</span>
                        {fileIssueCount > 0 && (
                          <span className="px-1 rounded-full bg-[var(--sl-crimson)] text-white text-[9px] leading-tight">
                            {fileIssueCount}
                          </span>
                        )}
                      </button>
                      {fileNames.length > 1 && (
                        <button
                          type="button"
                          aria-label={`${t('models.deleteFileButton')} ${filePath}`}
                          onClick={() => handleDeleteFile(filePath)}
                          className="pr-1.5 text-[var(--sl-ink-subtle)] hover:text-[var(--sl-crimson)]"
                        >
                          <Trash2 className="w-3 h-3" />
                        </button>
                      )}
                    </div>
                  );
                })}
              </div>
            </div>

            <div className="flex-1 min-h-0 overflow-hidden">
              <YamlCodeEditor
                filePath={activeFilePath}
                value={activeContent}
                onChange={handleUpdateActiveFile}
                issues={validationResult?.issues ?? []}
                activeLine={activeLine}
              />
            </div>
          </div>
        </div>
      )}

      {/* Scaffold from Table Modal */}
      <ScaffoldFromTableModal
        open={scaffoldOpen}
        onClose={() => setScaffoldOpen(false)}
        initialDatasourceId={datasourceParam}
        currentDomain={effectiveDomain}
        activeFilePath={activeFilePath}
        onApplyYaml={handleApplyScaffold}
      />

      {/* New Domain Draft Modal */}
      {draftModalOpen && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4 backdrop-blur-[1px]"
          onClick={(e) => {
            if (e.target === e.currentTarget) setDraftModalOpen(false);
          }}
        >
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby="new-draft-title"
            className="w-full max-w-md rounded-lg border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] shadow-2xl overflow-hidden"
          >
            <div className="px-5 py-3.5 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex items-center justify-between">
              <h3 id="new-draft-title" className="text-sm font-bold">
                {t('models.newDraftModalTitle')}
              </h3>
              <button
                type="button"
                onClick={() => setDraftModalOpen(false)}
                aria-label={t('common.close')}
                className="p-1 rounded text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <form onSubmit={handleCreateDraft} className="p-5 space-y-3.5">
              <div>
                <label
                  htmlFor="draft-domain-input"
                  className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
                >
                  {t('models.newDraftDomainLabel')}
                </label>
                <input
                  id="draft-domain-input"
                  type="text"
                  value={draftDomainInput}
                  onChange={(e) => setDraftDomainInput(e.target.value)}
                  placeholder={t('models.newDraftDomainPlaceholder')}
                  className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
                />
              </div>

              <div>
                <label
                  htmlFor="draft-datasource-input"
                  className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
                >
                  {t('models.newDraftDatasourceLabel')}
                </label>
                <input
                  id="draft-datasource-input"
                  type="text"
                  list="draft-datasource-options"
                  value={draftDatasourceInput}
                  onChange={(e) => setDraftDatasourceInput(e.target.value)}
                  className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
                />
                <datalist id="draft-datasource-options">
                  {datasources.map((ds) => (
                    <option key={ds.id} value={ds.name} />
                  ))}
                </datalist>
              </div>

              <div>
                <label
                  htmlFor="draft-display-name-input"
                  className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
                >
                  {t('models.newDraftDisplayNameLabel')}
                </label>
                <input
                  id="draft-display-name-input"
                  type="text"
                  value={draftDisplayNameInput}
                  onChange={(e) => setDraftDisplayNameInput(e.target.value)}
                  className="w-full px-3 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs text-[var(--sl-ink)]"
                />
              </div>

              {draftFormError && (
                <div role="alert" className="text-xs font-mono text-[var(--sl-crimson)]">
                  {draftFormError}
                </div>
              )}

              <div className="flex justify-end gap-2 pt-1">
                <button
                  type="button"
                  onClick={() => setDraftModalOpen(false)}
                  className="px-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] text-xs"
                >
                  {t('common.cancel')}
                </button>
                <button
                  type="submit"
                  className="px-4 py-1.5 rounded-md bg-[var(--sl-accent)] hover:bg-[var(--sl-accent-hover)] text-white dark:text-[#0C1014] text-xs font-semibold"
                >
                  {t('models.newDraftCreate')}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* Version History Drawer */}
      {versionsOpen && (
        <div
          className="fixed inset-0 z-50 flex justify-end bg-black/45 backdrop-blur-[1px]"
          onClick={(e) => {
            if (e.target === e.currentTarget) setVersionsOpen(false);
          }}
        >
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby="versions-drawer-title"
            className="w-full max-w-lg h-full bg-[var(--sl-surface)] border-l border-[var(--sl-border-strong)] shadow-2xl flex flex-col"
          >
            <div className="px-5 py-4 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex items-center justify-between">
              <div>
                <div className="text-[11px] font-mono uppercase tracking-wider text-[var(--sl-accent)]">
                  {selectedDomain}
                </div>
                <h3 id="versions-drawer-title" className="text-base font-bold">
                  {t('models.versionsTitle')}
                </h3>
              </div>
              <button
                type="button"
                onClick={() => setVersionsOpen(false)}
                aria-label={t('common.close')}
                className="p-1.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] text-[var(--sl-ink-muted)]"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <div className="flex-1 overflow-y-auto p-4 space-y-2.5">
              {versionActionMsg && (
                <div className="p-2.5 rounded border border-[var(--sl-emerald)]/40 bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)] text-xs font-mono">
                  {versionActionMsg}
                </div>
              )}
              {versionActionError && (
                <div className="p-2.5 rounded border border-[var(--sl-crimson)]/40 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] text-xs font-mono">
                  {versionActionError}
                </div>
              )}
              {versionsQuery.isLoading ? (
                <div className="text-xs font-mono text-[var(--sl-ink-subtle)]">
                  {t('models.versionsLoading')}
                </div>
              ) : (versionsQuery.data ?? []).length === 0 ? (
                <div className="text-xs text-[var(--sl-ink-muted)]">
                  {t('models.versionsEmpty')}
                </div>
              ) : (
                (versionsQuery.data ?? []).map((ver) => (
                  <div
                    key={ver.id}
                    className="rounded-lg border border-[var(--sl-border)] bg-[var(--sl-bg)] p-3 space-y-1.5 font-mono text-xs"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-bold text-[var(--sl-ink)]">v{ver.version_num}</span>
                      <span
                        className={`px-2 py-0.5 rounded border text-[10px] font-semibold ${
                          ver.status === 'published'
                            ? 'border-[var(--sl-emerald)]/30 bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)]'
                            : ver.status === 'draft'
                              ? 'border-[var(--sl-amber)]/30 bg-[var(--sl-amber-soft)] text-[var(--sl-amber)]'
                              : 'border-[var(--sl-border)] bg-[var(--sl-surface)] text-[var(--sl-ink-muted)]'
                        }`}
                      >
                        {ver.status}
                      </span>
                    </div>
                    <div className="text-[11px] text-[var(--sl-ink-muted)]">
                      {t('models.versionCreatedBy')}: {ver.created_by}
                    </div>
                    <div className="text-[11px] text-[var(--sl-ink-muted)]">
                      {t('models.versionPublishedAt')}: {formatTimestamp(ver.published_at)}
                    </div>
                    <div className="text-[10px] text-[var(--sl-ink-subtle)] truncate">
                      {t('models.checksumLabel')}: {ver.checksum_sha256}
                    </div>
                    {ver.status !== 'published' && (
                      <div className="flex items-center gap-2 pt-1">
                        {ver.status === 'draft' ? (
                          <button
                            type="button"
                            onClick={() => void handlePublishDraft(ver.version_num)}
                            className="px-2 py-1 rounded bg-[var(--sl-accent)] text-white dark:text-[#0C1014] text-[10px] font-semibold"
                          >
                            Publish Draft
                          </button>
                        ) : (
                          <button
                            type="button"
                            onClick={() => void handleRollback(ver.version_num)}
                            className="px-2 py-1 rounded border border-[var(--sl-amber)]/40 bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] text-[10px] font-semibold"
                          >
                            Rollback
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => void handleDiffWithActive(ver.version_num)}
                          className="px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-[10px] font-medium"
                        >
                          Diff vs Active
                        </button>
                      </div>
                    )}
                  </div>
                ))
              )}
              {diffResult && (
                <div className="rounded-lg border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] p-3 space-y-2 text-[11px] font-mono">
                  <div className="flex items-center justify-between font-semibold">
                    <span>
                      Diff v{diffResult.from_version} → v{diffResult.to_version}
                    </span>
                    <button type="button" onClick={() => setDiffResult(null)} className="text-[var(--sl-ink-subtle)]">
                      <X className="w-3.5 h-3.5" />
                    </button>
                  </div>
                  <div>
                    Entities +{diffResult.entities.added.length} / -{diffResult.entities.removed.length} / ~{diffResult.entities.modified.length}
                    {' · '}
                    Metrics +{diffResult.metrics.added.length} / -{diffResult.metrics.removed.length} / ~{diffResult.metrics.modified.length}
                  </div>
                  {Object.entries(diffResult.file_diffs).map(([filePath, patch]) => (
                    <pre key={filePath} className="p-2 rounded border border-[var(--sl-border)] bg-[var(--sl-surface)] overflow-x-auto text-[10px]">
                      {patch}
                    </pre>
                  ))}
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
