import {
  BookOpen,
  Boxes,
  Calculator,
  CheckCircle,
  EyeOff,
  FileCode2,
  GitFork,
  Key,
  Layers,
  Save,
  Settings2,
  ShieldAlert,
} from 'lucide-react';
import { useEffect, useState, type FormEvent } from 'react';
import type { DatasourcePublic } from '../../lib/api';
import { useI18n } from '../../lib/i18n';
import type {
  DomainMetadataPatch,
  DomainExploratoryPolicyInput,
  EntityPatchInput,
  GlossaryInput,
  MetricInput,
  ParsedDomainPreview,
  RelationshipInput,
} from '../../lib/yamlParser';
import { EntityEditor } from './EntityEditor';
import {
  GlossaryEditorSection,
  MetricsEditorSection,
} from './MetricsGlossaryEditor';
import type { SelectedRelationshipKey } from './ModelGraphView';
import { RelationshipEditor } from './RelationshipEditor';

export type InspectorTab = 'properties' | 'metrics' | 'glossary' | 'domain';

interface ModelAssetInspectorProps {
  preview: ParsedDomainPreview;
  datasources: DatasourcePublic[];
  selectedEntity: string | null;
  selectedRelationship: SelectedRelationshipKey | null;
  activeTab: InspectorTab;
  onTabChange: (tab: InspectorTab) => void;
  onSelectEntity: (entityName: string | null) => void;
  onSelectRelationship: (rel: SelectedRelationshipKey | null) => void;
  onUpdateDomainMeta: (patch: DomainMetadataPatch) => void;
  onUpdateEntity: (entityName: string, patch: EntityPatchInput) => void;
  onRemoveEntity: (entityName: string) => void;
  onSaveRelationship: (
    sourceEntity: string,
    originalMatch: { name: string; targetEntity: string } | null,
    input: RelationshipInput,
  ) => void;
  onRemoveRelationship: (
    sourceEntity: string,
    relName: string,
    targetEntity: string,
  ) => void;
  onSaveMetric: (originalName: string | null, input: MetricInput) => void;
  onRemoveMetric: (metricName: string) => void;
  onSaveGlossary: (originalTerm: string | null, input: GlossaryInput) => void;
  onRemoveGlossary: (term: string) => void;
  onOpenYamlDrawer: () => void;
}

export function ModelAssetInspector({
  preview,
  datasources,
  selectedEntity,
  selectedRelationship,
  activeTab,
  onTabChange,
  onSelectEntity,
  onSelectRelationship,
  onUpdateDomainMeta,
  onUpdateEntity,
  onRemoveEntity,
  onSaveRelationship,
  onRemoveRelationship,
  onSaveMetric,
  onRemoveMetric,
  onSaveGlossary,
  onRemoveGlossary,
  onOpenYamlDrawer,
}: ModelAssetInspectorProps) {
  const { t } = useI18n();

  const [domainDisplayName, setDomainDisplayName] = useState(preview.displayName ?? '');
  const [domainDatasource, setDomainDatasource] = useState(preview.datasource);
  const [domainTimezone, setDomainTimezone] = useState(preview.timezone || 'UTC');
  const [exploratoryEnabled, setExploratoryEnabled] = useState(preview.exploratory.enabled);
  const [allowedRoles, setAllowedRoles] = useState(preview.exploratory.allowedRoles.join(', '));
  const [exploratoryPolicyError, setExploratoryPolicyError] = useState<string | null>(null);
  const [exploratoryLimits, setExploratoryLimits] = useState<Record<string, string>>({
    maxRangeDays: preview.exploratory.maxRangeDays?.toString() ?? '', maxAggregations: preview.exploratory.maxAggregations?.toString() ?? '', maxDimensions: preview.exploratory.maxDimensions?.toString() ?? '', maxFilters: preview.exploratory.maxFilters?.toString() ?? '', maxAggregationFilters: preview.exploratory.maxAggregationFilters?.toString() ?? '', maxHaving: preview.exploratory.maxHaving?.toString() ?? '', maxJoinDepth: preview.exploratory.maxJoinDepth?.toString() ?? '', maxLimit: preview.exploratory.maxLimit?.toString() ?? '',
  });

  useEffect(() => {
    setDomainDisplayName(preview.displayName ?? '');
    setDomainDatasource(preview.datasource);
    setDomainTimezone(preview.timezone || 'UTC');
    setExploratoryEnabled(preview.exploratory.enabled);
    setAllowedRoles(preview.exploratory.allowedRoles.join(', '));
    setExploratoryLimits({ maxRangeDays: preview.exploratory.maxRangeDays?.toString() ?? '', maxAggregations: preview.exploratory.maxAggregations?.toString() ?? '', maxDimensions: preview.exploratory.maxDimensions?.toString() ?? '', maxFilters: preview.exploratory.maxFilters?.toString() ?? '', maxAggregationFilters: preview.exploratory.maxAggregationFilters?.toString() ?? '', maxHaving: preview.exploratory.maxHaving?.toString() ?? '', maxJoinDepth: preview.exploratory.maxJoinDepth?.toString() ?? '', maxLimit: preview.exploratory.maxLimit?.toString() ?? '' });
  }, [preview.displayName, preview.datasource, preview.timezone, preview.exploratory]);

  if (preview.parseError) {
    return (
      <div
        data-testid="model-asset-inspector"
        className="p-4 text-xs font-mono text-[var(--sl-crimson)] space-y-3"
      >
        <div>
          {t('models.graphParseError')}: {preview.parseError}
        </div>
        <button
          type="button"
          onClick={onOpenYamlDrawer}
          className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs text-[var(--sl-ink)]"
        >
          <FileCode2 className="w-3.5 h-3.5" />
          <span>{t('models.openYamlDrawer')}</span>
        </button>
      </div>
    );
  }

  const activeRelObj = selectedRelationship
    ? preview.relationships.find(
        (r) =>
          r.sourceEntity === selectedRelationship.sourceEntity &&
          r.targetEntity === selectedRelationship.targetEntity &&
          r.name === selectedRelationship.name,
      ) ?? null
    : null;

  const activeEntityObj = selectedEntity
    ? preview.entities.find((e) => e.name === selectedEntity) ?? null
    : null;

  function handleSaveDomainMeta(e: FormEvent) {
    e.preventDefault();
    const entries = Object.entries(exploratoryLimits).filter(([, raw]) => raw.trim());
    const invalid = entries.find(([, raw]) => !Number.isInteger(Number(raw)) || Number(raw) < 1);
    if (invalid) {
      setExploratoryPolicyError(`${t('models.invalidPositiveLimit')}: ${invalid[0]}`);
      return;
    }
    setExploratoryPolicyError(null);
    const exploratory: DomainExploratoryPolicyInput = {
      enabled: exploratoryEnabled,
      allowedRoles: allowedRoles.split(',').map((role) => role.trim()).filter(Boolean),
      ...Object.fromEntries(entries.map(([key, raw]) => [key, Number(raw)])),
    };
    onUpdateDomainMeta({ displayName: domainDisplayName.trim() || null, datasource: domainDatasource.trim(), timezone: domainTimezone.trim() || 'UTC', exploratory });
  }

  return (
    <div
      data-testid="model-asset-inspector"
      className="flex flex-col h-[580px] overflow-hidden"
    >
      {/* Inspector Mode Tabs */}
      <div
        role="tablist"
        className="px-2.5 py-2 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex flex-wrap items-center gap-1"
      >
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'properties'}
          data-testid="inspector-tab-properties"
          onClick={() => onTabChange('properties')}
          className={`inline-flex items-center gap-1 px-2.5 py-1 rounded text-xs font-semibold transition-colors ${
            activeTab === 'properties'
              ? 'bg-[var(--sl-accent-soft)] text-[var(--sl-accent)]'
              : 'text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]'
          }`}
        >
          <Boxes className="w-3.5 h-3.5" />
          <span>{t('models.tabProperties')}</span>
        </button>

        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'metrics'}
          data-testid="inspector-tab-metrics"
          onClick={() => onTabChange('metrics')}
          className={`inline-flex items-center gap-1 px-2.5 py-1 rounded text-xs font-semibold transition-colors ${
            activeTab === 'metrics'
              ? 'bg-[var(--sl-accent-soft)] text-[var(--sl-accent)]'
              : 'text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]'
          }`}
        >
          <Calculator className="w-3.5 h-3.5" />
          <span>
            {t('models.inspectorMetrics')} ({preview.metrics.length})
          </span>
        </button>

        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'glossary'}
          data-testid="inspector-tab-glossary"
          onClick={() => onTabChange('glossary')}
          className={`inline-flex items-center gap-1 px-2.5 py-1 rounded text-xs font-semibold transition-colors ${
            activeTab === 'glossary'
              ? 'bg-[var(--sl-accent-soft)] text-[var(--sl-accent)]'
              : 'text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]'
          }`}
        >
          <BookOpen className="w-3.5 h-3.5" />
          <span>
            {t('models.inspectorGlossary')} ({preview.glossary.length})
          </span>
        </button>

        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'domain'}
          data-testid="inspector-tab-domain"
          onClick={() => onTabChange('domain')}
          className={`inline-flex items-center gap-1 px-2.5 py-1 rounded text-xs font-semibold transition-colors ${
            activeTab === 'domain'
              ? 'bg-[var(--sl-accent-soft)] text-[var(--sl-accent)]'
              : 'text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]'
          }`}
        >
          <Settings2 className="w-3.5 h-3.5" />
          <span>{t('models.tabDomainSettings')}</span>
        </button>
      </div>

      {/* Scrollable Inspector Content */}
      <div className="flex-1 overflow-y-auto p-3.5">
        {activeTab === 'properties' && activeRelObj && (
          <RelationshipEditor
            relationship={activeRelObj}
            sourceEntity={preview.entities.find((e) => e.name === activeRelObj.sourceEntity)}
            targetEntity={preview.entities.find((e) => e.name === activeRelObj.targetEntity)}
            onSave={onSaveRelationship}
            onDelete={onRemoveRelationship}
            onBackToEntity={(entityName) => {
              onSelectRelationship(null);
              onSelectEntity(entityName);
            }}
          />
        )}

        {activeTab === 'properties' && !activeRelObj && activeEntityObj && (
          <EntityEditor
            entity={activeEntityObj}
            allEntities={preview.entities}
            onSaveEntity={onUpdateEntity}
            onRemoveEntity={onRemoveEntity}
            onSelectRelationship={(rel) => onSelectRelationship(rel)}
            onCreateRelationship={(src, input) => {
              onSaveRelationship(src, null, input);
              onSelectRelationship({
                sourceEntity: src,
                targetEntity: input.targetEntity,
                name: input.name,
              });
            }}
            onBackToOverview={() => onSelectEntity(null)}
          />
        )}

        {activeTab === 'properties' && !activeRelObj && !activeEntityObj && (
          <div className="space-y-3">
            <div className="text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
              {t('models.inspectorEntities')} ({preview.entities.length})
            </div>

            {preview.entities.length === 0 ? (
              <div className="p-3 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] text-xs text-[var(--sl-ink-muted)]">
                {t('models.inspectorNoEntities')}
              </div>
            ) : (
              <div className="space-y-2">
                {preview.entities.map((entity) => (
                  <button
                    key={entity.name}
                    type="button"
                    data-testid={`inspector-entity-${entity.name}`}
                    onClick={() => onSelectEntity(entity.name)}
                    className="w-full text-left rounded-lg border border-[var(--sl-border)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] p-3 transition-colors space-y-1.5"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-2 min-w-0">
                        <span className="font-mono text-xs font-bold text-[var(--sl-ink)]">
                          {entity.name}
                        </span>
                        {entity.displayName && (
                          <span className="text-xs text-[var(--sl-ink-muted)] truncate">
                            {entity.displayName}
                          </span>
                        )}
                      </div>
                      {(entity.physicalTable || entity.virtualView) && (
                        <span className="font-mono text-[10px] px-1.5 py-0.5 rounded border border-[var(--sl-border)] bg-[var(--sl-surface)] text-[var(--sl-ink-muted)] truncate max-w-[140px]">
                          {entity.physicalTable ?? 'virtual_view'}
                        </span>
                      )}
                    </div>

                    <div className="flex flex-wrap items-center gap-2 text-[11px] font-mono text-[var(--sl-ink-muted)]">
                      <span className="inline-flex items-center gap-1">
                        <Key className="w-3 h-3 text-[var(--sl-amber)]" />
                        <span>{entity.primaryKey || t('common.none')}</span>
                      </span>
                      <span>
                        · {entity.dimensions.length} {t('models.graphDimsLabel')}
                      </span>
                      <span>
                        · {entity.measures.length} {t('models.inspectorMeasures')}
                      </span>
                      {entity.relationships.length > 0 && (
                        <span className="inline-flex items-center gap-0.5 text-[var(--sl-accent)]">
                          · <GitFork className="w-3 h-3" /> {entity.relationships.length}
                        </span>
                      )}
                    </div>

                    {/* Governance badges summary */}
                    <div className="flex flex-wrap gap-1">
                      {entity.dimensions.some((d) => d.hidden) && (
                        <span className="inline-flex items-center gap-0.5 px-1.5 py-0.2 rounded bg-[var(--sl-surface)] border border-[var(--sl-border)] text-[9px] font-mono text-[var(--sl-ink-muted)]">
                          <EyeOff className="w-2.5 h-2.5" />
                          <span>{t('models.badgeHidden')}</span>
                        </span>
                      )}
                      {entity.dimensions.some((d) => d.sensitivity) && (
                        <span className="inline-flex items-center gap-0.5 px-1.5 py-0.2 rounded bg-[var(--sl-crimson-soft)] border border-[var(--sl-crimson)]/30 text-[9px] font-mono text-[var(--sl-crimson)]">
                          <ShieldAlert className="w-2.5 h-2.5" />
                          <span>{t('models.badgePiiMask')}</span>
                        </span>
                      )}
                      {entity.dimensions.some((d) => d.isPartition) && (
                        <span className="inline-flex items-center gap-0.5 px-1.5 py-0.2 rounded bg-[var(--sl-amber-soft)] border border-[var(--sl-amber)]/30 text-[9px] font-mono text-[var(--sl-amber)]">
                          <Layers className="w-2.5 h-2.5" />
                          <span>{t('models.badgePartition')}</span>
                        </span>
                      )}
                    </div>
                  </button>
                ))}
              </div>
            )}
          </div>
        )}

        {activeTab === 'metrics' && (
          <MetricsEditorSection
            metrics={preview.metrics}
            entities={preview.entities}
            onSaveMetric={onSaveMetric}
            onRemoveMetric={onRemoveMetric}
          />
        )}

        {activeTab === 'glossary' && (
          <GlossaryEditorSection
            glossary={preview.glossary}
            metrics={preview.metrics}
            onSaveGlossary={onSaveGlossary}
            onRemoveGlossary={onRemoveGlossary}
          />
        )}

        {activeTab === 'domain' && (
          <div data-testid="inspector-domain-panel" className="space-y-5">
            <form onSubmit={handleSaveDomainMeta} className="space-y-3">
              <div className="flex items-center justify-between">
                <span className="text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
                  {t('models.domainMetaHeading')}
                </span>
                <button
                  type="submit"
                  className="inline-flex items-center gap-1 px-2.5 py-1 rounded bg-[var(--sl-accent)] text-white dark:text-[#0C1014] text-xs font-semibold"
                >
                  <Save className="w-3 h-3" />
                  <span>{t('common.save')}</span>
                </button>
              </div>

              <div>
                <label
                  htmlFor="domain-meta-display-name"
                  className="block text-[10px] font-semibold uppercase text-[var(--sl-ink-muted)] mb-1"
                >
                  {t('models.displayNameLabel')}
                </label>
                <input
                  id="domain-meta-display-name"
                  type="text"
                  value={domainDisplayName}
                  onChange={(e) => setDomainDisplayName(e.target.value)}
                  className="w-full px-2.5 py-1.5 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs"
                />
              </div>

              <div>
                <label
                  htmlFor="domain-meta-datasource"
                  className="block text-[10px] font-semibold uppercase text-[var(--sl-ink-muted)] mb-1"
                >
                  {t('models.newDraftDatasourceLabel')}
                </label>
                <input
                  id="domain-meta-datasource"
                  type="text"
                  list="domain-meta-ds-list"
                  value={domainDatasource}
                  onChange={(e) => setDomainDatasource(e.target.value)}
                  className="w-full px-2.5 py-1.5 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono"
                />
                <datalist id="domain-meta-ds-list">
                  {datasources.map((ds) => (
                    <option key={ds.id} value={ds.name} />
                  ))}
                </datalist>
              </div>

              <div>
                <label
                  htmlFor="domain-meta-timezone"
                  className="block text-[10px] font-semibold uppercase text-[var(--sl-ink-muted)] mb-1"
                >
                  Timezone
                </label>
                <input
                  id="domain-meta-timezone"
                  type="text"
                  value={domainTimezone}
                  onChange={(e) => setDomainTimezone(e.target.value)}
                  placeholder="UTC"
                  className="w-full px-2.5 py-1.5 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono"
                />
              </div>

              <section className="space-y-2 pt-2 border-t border-[var(--sl-border)]" data-testid="domain-exploratory-policy">
                <label className="flex items-center justify-between gap-2 text-xs font-semibold text-[var(--sl-ink)]">
                  {t('models.exploratoryDomainEnabled')}
                  <input aria-label={t('models.exploratoryDomainEnabled')} type="checkbox" checked={exploratoryEnabled} onChange={(e) => setExploratoryEnabled(e.target.checked)} />
                </label>
                <div><label htmlFor="domain-exploratory-roles" className="block text-[10px] font-semibold uppercase text-[var(--sl-ink-muted)] mb-1">{t('models.allowedRolesLabel')}</label><input id="domain-exploratory-roles" value={allowedRoles} onChange={(e) => setAllowedRoles(e.target.value)} placeholder="analyst, data_engineer" className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono" /></div>
                {exploratoryPolicyError && <div role="alert" className="text-xs text-[var(--sl-crimson)]">{exploratoryPolicyError}</div>}
                <div className="grid grid-cols-2 gap-2">
                  {([['maxRangeDays', 'models.maxRangeDaysLabel'], ['maxAggregations', 'models.maxAggregationsLabel'], ['maxDimensions', 'models.maxDimensionsLabel'], ['maxFilters', 'models.maxFiltersLabel'], ['maxAggregationFilters', 'models.maxAggregationFiltersLabel'], ['maxHaving', 'models.maxHavingLabel'], ['maxJoinDepth', 'models.maxJoinDepthLabel'], ['maxLimit', 'models.maxLimitLabel']] as const).map(([key, label]) => <div key={key}><label htmlFor={`domain-${key}`} className="block text-[10px] text-[var(--sl-ink-muted)] mb-0.5">{t(label)}</label><input id={`domain-${key}`} type="number" min="1" value={exploratoryLimits[key] ?? ''} onChange={(e) => setExploratoryLimits((prev) => ({ ...prev, [key]: e.target.value }))} className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono" /></div>)}
                </div>
              </section>
            </form>

            {/* Verified Queries Summary */}
            <section className="space-y-2 pt-3 border-t border-[var(--sl-border)]">
              <div className="flex items-center justify-between">
                <span className="inline-flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
                  <CheckCircle className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
                  <span>
                    {t('models.inspectorVerifiedQueries')} ({preview.verifiedQueries.length})
                  </span>
                </span>
                <button
                  type="button"
                  onClick={onOpenYamlDrawer}
                  className="inline-flex items-center gap-1 text-[11px] font-mono text-[var(--sl-accent)] hover:underline"
                >
                  <FileCode2 className="w-3 h-3" />
                  <span>{t('models.editInYaml')}</span>
                </button>
              </div>

              {preview.verifiedQueries.length === 0 ? (
                <div className="text-xs text-[var(--sl-ink-muted)]">
                  {t('models.inspectorNoQueries')}
                </div>
              ) : (
                <div className="space-y-1.5">
                  {preview.verifiedQueries.map((vq) => (
                    <div
                      key={vq.id}
                      className="rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] px-3 py-2 text-xs space-y-1"
                    >
                      <div className="font-mono text-[10px] text-[var(--sl-accent)]">{vq.id}</div>
                      <div className="text-[var(--sl-ink)] font-medium">{vq.question}</div>
                    </div>
                  ))}
                </div>
              )}
            </section>
          </div>
        )}
      </div>
    </div>
  );
}
