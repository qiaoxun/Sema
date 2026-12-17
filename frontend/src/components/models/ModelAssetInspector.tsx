import {
  BookOpen,
  Boxes,
  Calculator,
  CheckCircle,
  EyeOff,
  GitFork,
  Key,
  Layers,
  ShieldAlert,
} from 'lucide-react';
import { useI18n } from '../../lib/i18n';
import type { ParsedDomainPreview, ParsedMetric } from '../../lib/yamlParser';

interface ModelAssetInspectorProps {
  preview: ParsedDomainPreview;
  selectedEntity: string | null;
  onSelectEntity: (entityName: string) => void;
}

function metricTypeBadgeClass(type: string): string {
  switch (type) {
    case 'atomic':
      return 'bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] border-[var(--sl-accent)]/30';
    case 'derived':
      return 'bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] border-[var(--sl-amber)]/30';
    case 'composite':
      return 'bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)] border-[var(--sl-emerald)]/30';
    default:
      return 'bg-[var(--sl-bg)] text-[var(--sl-ink-muted)] border-[var(--sl-border)]';
  }
}

export function ModelAssetInspector({
  preview,
  selectedEntity,
  onSelectEntity,
}: ModelAssetInspectorProps) {
  const { t } = useI18n();

  if (preview.parseError) {
    return (
      <div className="p-4 text-xs font-mono text-[var(--sl-crimson)]">
        {t('models.graphParseError')}: {preview.parseError}
      </div>
    );
  }

  const metricsByType = (['atomic', 'derived', 'composite'] as const).map((metricType) => ({
    type: metricType,
    items: preview.metrics.filter((m) => m.type === metricType),
  }));
  const otherMetrics: ParsedMetric[] = preview.metrics.filter(
    (m) => m.type !== 'atomic' && m.type !== 'derived' && m.type !== 'composite',
  );

  return (
    <div
      data-testid="model-asset-inspector"
      className="h-[460px] overflow-y-auto p-4 space-y-5"
    >
      {/* Entities Section */}
      <section className="space-y-2.5">
        <div className="flex items-center justify-between text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
          <span className="inline-flex items-center gap-1.5">
            <Boxes className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
            <span>
              {t('models.inspectorEntities')} ({preview.entities.length})
            </span>
          </span>
        </div>

        {preview.entities.length === 0 ? (
          <div className="text-xs text-[var(--sl-ink-muted)]">
            {t('models.inspectorNoEntities')}
          </div>
        ) : (
          <div className="space-y-2.5">
            {preview.entities.map((entity) => {
              const isSelected = selectedEntity === entity.name;
              return (
                <div
                  key={entity.name}
                  data-testid={`inspector-entity-${entity.name}`}
                  onClick={() => onSelectEntity(entity.name)}
                  className={`rounded-lg border p-3 transition-colors cursor-pointer space-y-2 ${
                    isSelected
                      ? 'border-[var(--sl-accent)] bg-[var(--sl-accent-soft)]/35 ring-1 ring-[var(--sl-accent)]/30'
                      : 'border-[var(--sl-border)] bg-[var(--sl-bg)] hover:border-[var(--sl-border-strong)]'
                  }`}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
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
                      <span className="font-mono text-[10px] px-1.5 py-0.5 rounded border border-[var(--sl-border)] bg-[var(--sl-surface)] text-[var(--sl-ink-muted)]">
                        {entity.physicalTable ?? 'virtual_view'}
                      </span>
                    )}
                  </div>

                  <div className="flex flex-wrap items-center gap-2 text-[11px] font-mono text-[var(--sl-ink-muted)]">
                    <span className="inline-flex items-center gap-1">
                      <Key className="w-3 h-3 text-[var(--sl-amber)]" />
                      <span>
                        {t('models.inspectorPrimaryKey')}: {entity.primaryKey || t('common.none')}
                      </span>
                    </span>
                    {entity.defaultTimeDimension && (
                      <span>
                        · {t('models.inspectorDefaultTime')}: {entity.defaultTimeDimension}
                      </span>
                    )}
                  </div>

                  {/* Dimensions with hidden / pii_mask / partition badges */}
                  <div className="space-y-1">
                    <div className="text-[10px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
                      {t('models.inspectorDimensions')} ({entity.dimensions.length})
                    </div>
                    <div className="flex flex-wrap gap-1.5">
                      {entity.dimensions.map((dim) => {
                        const isPii = Boolean(dim.sensitivity);
                        return (
                          <div
                            key={dim.name}
                            className="inline-flex items-center gap-1 px-2 py-0.5 rounded border border-[var(--sl-border)] bg-[var(--sl-surface)] text-[11px] font-mono"
                          >
                            <span className="text-[var(--sl-ink)]">{dim.name}</span>
                            <span className="text-[10px] text-[var(--sl-ink-subtle)]">
                              :{dim.type}
                            </span>
                            {dim.hidden && (
                              <span className="inline-flex items-center gap-0.5 px-1 py-0.2 rounded bg-[var(--sl-bg)] text-[var(--sl-ink-muted)] border border-[var(--sl-border-strong)] text-[9px]">
                                <EyeOff className="w-2.5 h-2.5" />
                                <span>{t('models.badgeHidden')}</span>
                              </span>
                            )}
                            {isPii && (
                              <span className="inline-flex items-center gap-0.5 px-1 py-0.2 rounded bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] border border-[var(--sl-crimson)]/30 text-[9px]">
                                <ShieldAlert className="w-2.5 h-2.5" />
                                <span>
                                  {dim.sensitivity === 'pii_mask' || dim.sensitivity === 'pii'
                                    ? t('models.badgePiiMask')
                                    : dim.sensitivity}
                                </span>
                              </span>
                            )}
                            {dim.isPartition && (
                              <span className="inline-flex items-center gap-0.5 px-1 py-0.2 rounded bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] border border-[var(--sl-amber)]/30 text-[9px]">
                                <Layers className="w-2.5 h-2.5" />
                                <span>{t('models.badgePartition')}</span>
                              </span>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  </div>

                  {/* Measures */}
                  {entity.measures.length > 0 && (
                    <div className="space-y-1">
                      <div className="text-[10px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
                        {t('models.inspectorMeasures')} ({entity.measures.length})
                      </div>
                      <div className="flex flex-wrap gap-1.5">
                        {entity.measures.map((meas) => (
                          <span
                            key={meas.name}
                            className="inline-flex items-center gap-1 px-2 py-0.5 rounded border border-[var(--sl-emerald)]/30 bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)] text-[11px] font-mono"
                          >
                            <span>{meas.name}</span>
                            <span className="text-[10px] opacity-80">:{meas.type}</span>
                          </span>
                        ))}
                      </div>
                    </div>
                  )}

                  {/* Relationships */}
                  {entity.relationships.length > 0 && (
                    <div className="space-y-1">
                      <div className="text-[10px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
                        {t('models.inspectorRelationships')} ({entity.relationships.length})
                      </div>
                      <div className="space-y-1">
                        {entity.relationships.map((rel) => (
                          <div
                            key={`${rel.name}-${rel.targetEntity}`}
                            className="flex items-center gap-1.5 text-[11px] font-mono text-[var(--sl-ink-muted)]"
                          >
                            <GitFork className="w-3 h-3 text-[var(--sl-accent)] shrink-0" />
                            <span className="text-[var(--sl-ink)] font-semibold">{rel.name}</span>
                            <span>→ {rel.targetEntity}</span>
                            <span className="px-1 rounded border border-[var(--sl-border)] bg-[var(--sl-surface)] text-[10px]">
                              {rel.cardinality}
                            </span>
                            {rel.joinOn && (
                              <span className="text-[10px] text-[var(--sl-ink-subtle)] truncate">
                                ({rel.joinOn})
                              </span>
                            )}
                          </div>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </section>

      {/* Metrics Section grouped by atomic / derived / composite */}
      <section className="space-y-2.5 pt-2 border-t border-[var(--sl-border)]">
        <div className="flex items-center justify-between text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
          <span className="inline-flex items-center gap-1.5">
            <Calculator className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
            <span>
              {t('models.inspectorMetrics')} ({preview.metrics.length})
            </span>
          </span>
        </div>

        {preview.metrics.length === 0 ? (
          <div className="text-xs text-[var(--sl-ink-muted)]">
            {t('models.inspectorNoMetrics')}
          </div>
        ) : (
          <div className="space-y-2">
            {[...metricsByType, ...(otherMetrics.length ? [{ type: 'other', items: otherMetrics }] : [])].map(
              (group) =>
                group.items.length > 0 && (
                  <div key={group.type} className="space-y-1.5">
                    <div className="text-[10px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
                      {group.type} ({group.items.length})
                    </div>
                    <div className="space-y-1.5">
                      {group.items.map((metric) => (
                        <div
                          key={metric.name}
                          data-testid={`inspector-metric-${metric.name}`}
                          className="rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] px-3 py-2 space-y-1"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="flex items-center gap-1.5 flex-wrap">
                              <span className="font-mono text-xs font-bold text-[var(--sl-ink)]">
                                {metric.name}
                              </span>
                              <span
                                className={`px-1.5 py-0.5 rounded border text-[10px] font-mono font-semibold ${metricTypeBadgeClass(metric.type)}`}
                              >
                                {metric.type}
                              </span>
                              {metric.nonAdditive && (
                                <span className="px-1.5 py-0.5 rounded border border-[var(--sl-amber)]/30 bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] text-[10px] font-mono">
                                  {t('models.badgeNonAdditive')}
                                </span>
                              )}
                            </div>
                            {metric.entity && (
                              <span className="font-mono text-[10px] text-[var(--sl-ink-subtle)]">
                                {metric.entity}
                              </span>
                            )}
                          </div>
                          {(metric.expression || metric.baseMetric || metric.baseExpression) && (
                            <div className="font-mono text-[11px] text-[var(--sl-ink-muted)] truncate">
                              {metric.expression ??
                                metric.baseExpression ??
                                `base: ${metric.baseMetric}`}
                            </div>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>
                ),
            )}
          </div>
        )}
      </section>

      {/* Glossary Section */}
      <section className="space-y-2 pt-2 border-t border-[var(--sl-border)]">
        <div className="flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
          <BookOpen className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
          <span>
            {t('models.inspectorGlossary')} ({preview.glossary.length})
          </span>
        </div>
        {preview.glossary.length === 0 ? (
          <div className="text-xs text-[var(--sl-ink-muted)]">
            {t('models.inspectorNoGlossary')}
          </div>
        ) : (
          <div className="space-y-1.5">
            {preview.glossary.map((entry) => (
              <div
                key={entry.term}
                className="rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] px-3 py-2 text-xs space-y-1"
              >
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-semibold text-[var(--sl-ink)]">{entry.term}</span>
                  {entry.synonyms.map((syn) => (
                    <span
                      key={syn}
                      className="px-1.5 py-0.5 rounded bg-[var(--sl-surface)] border border-[var(--sl-border)] font-mono text-[10px] text-[var(--sl-ink-muted)]"
                    >
                      {syn}
                    </span>
                  ))}
                </div>
                {entry.definition && (
                  <p className="text-[11px] text-[var(--sl-ink-muted)]">{entry.definition}</p>
                )}
              </div>
            ))}
          </div>
        )}
      </section>

      {/* Verified Queries Section */}
      <section className="space-y-2 pt-2 border-t border-[var(--sl-border)]">
        <div className="flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
          <CheckCircle className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
          <span>
            {t('models.inspectorVerifiedQueries')} ({preview.verifiedQueries.length})
          </span>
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
  );
}
