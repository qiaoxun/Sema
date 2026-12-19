import { BookOpen, Calculator, Edit2, Plus, Trash2, X } from 'lucide-react';
import { useState, type FormEvent } from 'react';
import { useI18n } from '../../lib/i18n';
import type {
  GlossaryInput,
  MetricInput,
  ParsedEntity,
  ParsedGlossaryEntry,
  ParsedMetric,
} from '../../lib/yamlParser';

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

interface MetricsEditorSectionProps {
  metrics: ParsedMetric[];
  entities: ParsedEntity[];
  onSaveMetric: (originalName: string | null, input: MetricInput) => void;
  onRemoveMetric: (metricName: string) => void;
}

export function MetricsEditorSection({
  metrics,
  entities,
  onSaveMetric,
  onRemoveMetric,
}: MetricsEditorSectionProps) {
  const { t } = useI18n();
  const [editingOriginal, setEditingOriginal] = useState<string | null>(null);
  const [formOpen, setFormOpen] = useState(false);

  const [name, setName] = useState('');
  const [displayName, setDisplayName] = useState('');
  const [type, setType] = useState<'atomic' | 'derived' | 'composite'>('atomic');
  const [derivedMode, setDerivedMode] = useState<'base_metric' | 'base_expression'>('base_metric');
  const [entity, setEntity] = useState('');
  const [expression, setExpression] = useState('');
  const [baseMetric, setBaseMetric] = useState('');
  const [baseExpression, setBaseExpression] = useState('');
  const [filtersText, setFiltersText] = useState('');
  const [unit, setUnit] = useState('');
  const [nonAdditive, setNonAdditive] = useState(false);
  const [description, setDescription] = useState('');
  const [error, setError] = useState<string | null>(null);

  function openNew() {
    setEditingOriginal(null);
    setName('');
    setDisplayName('');
    setType('atomic');
    setDerivedMode('base_metric');
    setEntity(entities[0]?.name ?? '');
    setExpression('');
    setBaseMetric(metrics[0]?.name ?? '');
    setBaseExpression('');
    setFiltersText('');
    setUnit('');
    setNonAdditive(false);
    setDescription('');
    setError(null);
    setFormOpen(true);
  }

  function openEdit(m: ParsedMetric) {
    setEditingOriginal(m.name);
    setName(m.name);
    setDisplayName(m.displayName ?? '');
    const mType =
      m.type === 'derived' || m.type === 'composite' ? m.type : 'atomic';
    setType(mType);
    setDerivedMode(m.baseExpression ? 'base_expression' : 'base_metric');
    setEntity(m.entity ?? entities[0]?.name ?? '');
    setExpression(m.expression ?? '');
    setBaseMetric(m.baseMetric ?? '');
    setBaseExpression(m.baseExpression ?? '');
    setFiltersText(m.filters.join('\n'));
    setUnit(m.unit ?? '');
    setNonAdditive(m.nonAdditive);
    setDescription(m.description ?? '');
    setError(null);
    setFormOpen(true);
  }

  function handleSubmit(e: FormEvent) {
    e.preventDefault();
    const cleanName = name.trim();
    if (!cleanName) {
      setError(t('models.metricValidationName'));
      return;
    }
    if (type === 'atomic' && (!entity.trim() || !expression.trim())) {
      setError(t('models.metricValidationAtomic'));
      return;
    }
    if (type === 'derived') {
      if (derivedMode === 'base_metric' && !baseMetric.trim()) {
        setError(t('models.metricValidationDerived'));
        return;
      }
      if (derivedMode === 'base_expression' && (!entity.trim() || !baseExpression.trim())) {
        setError(t('models.metricValidationDerived'));
        return;
      }
    }
    if (type === 'composite' && !expression.trim()) {
      setError(t('models.metricValidationComposite'));
      return;
    }

    const filters = filtersText
      .split('\n')
      .map((line) => line.trim())
      .filter(Boolean);

    onSaveMetric(editingOriginal, {
      name: cleanName,
      displayName: displayName.trim() || null,
      type,
      entity: type === 'atomic' || (type === 'derived' && derivedMode === 'base_expression') ? entity.trim() : null,
      expression: type === 'atomic' || type === 'composite' ? expression.trim() : null,
      baseMetric: type === 'derived' && derivedMode === 'base_metric' ? baseMetric.trim() : null,
      baseExpression: type === 'derived' && derivedMode === 'base_expression' ? baseExpression.trim() : null,
      filters: type === 'derived' ? filters : [],
      nonAdditive,
      unit: unit.trim() || null,
      description: description.trim() || null,
    });
    setFormOpen(false);
  }

  const metricsByType = (['atomic', 'derived', 'composite'] as const).map((metricType) => ({
    type: metricType,
    items: metrics.filter((m) => m.type === metricType),
  }));
  const otherMetrics = metrics.filter(
    (m) => m.type !== 'atomic' && m.type !== 'derived' && m.type !== 'composite',
  );

  return (
    <div data-testid="inspector-metrics-panel" className="space-y-3">
      <div className="flex items-center justify-between">
        <span className="inline-flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
          <Calculator className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
          <span>
            {t('models.inspectorMetrics')} ({metrics.length})
          </span>
        </span>
        <button
          type="button"
          data-testid="add-metric-btn"
          onClick={openNew}
          className="inline-flex items-center gap-1 px-2 py-1 rounded border border-[var(--sl-accent)] bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] text-[11px] font-semibold hover:bg-[var(--sl-accent)] hover:text-white dark:hover:text-[#0C1014] transition-colors"
        >
          <Plus className="w-3 h-3" />
          <span>{t('models.addMetricButton')}</span>
        </button>
      </div>

      {formOpen && (
        <form
          data-testid="metric-editor-form"
          onSubmit={handleSubmit}
          className="rounded-lg border border-[var(--sl-accent)]/45 bg-[var(--sl-bg)] p-3 space-y-2.5"
        >
          <div className="flex items-center justify-between">
            <span className="text-xs font-bold text-[var(--sl-ink)]">
              {editingOriginal ? `${t('common.edit')}: ${editingOriginal}` : t('models.addMetricButton')}
            </span>
            <button
              type="button"
              onClick={() => setFormOpen(false)}
              aria-label={t('common.close')}
              className="p-0.5 text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>

          <div className="grid grid-cols-2 gap-2">
            <div>
              <label
                htmlFor="metric-name-input"
                className="block text-[10px] font-semibold uppercase text-[var(--sl-ink-muted)] mb-0.5"
              >
                {t('models.metricNameLabel')}
              </label>
              <input
                id="metric-name-input"
                type="text"
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="net_revenue"
                className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs font-mono"
              />
            </div>

            <div>
              <label
                htmlFor="metric-type-select"
                className="block text-[10px] font-semibold uppercase text-[var(--sl-ink-muted)] mb-0.5"
              >
                {t('models.metricTypeLabel')}
              </label>
              <select
                id="metric-type-select"
                value={type}
                onChange={(e) => setType(e.target.value as 'atomic' | 'derived' | 'composite')}
                className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs font-mono"
              >
                <option value="atomic">atomic</option>
                <option value="derived">derived</option>
                <option value="composite">composite</option>
              </select>
            </div>
          </div>

          {type === 'derived' && (
            <div className="flex items-center gap-2 text-[11px]">
              <button
                type="button"
                onClick={() => setDerivedMode('base_metric')}
                className={`px-2 py-0.5 rounded border ${
                  derivedMode === 'base_metric'
                    ? 'border-[var(--sl-accent)] bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] font-semibold'
                    : 'border-[var(--sl-border)] text-[var(--sl-ink-muted)]'
                }`}
              >
                base_metric
              </button>
              <button
                type="button"
                onClick={() => setDerivedMode('base_expression')}
                className={`px-2 py-0.5 rounded border ${
                  derivedMode === 'base_expression'
                    ? 'border-[var(--sl-accent)] bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] font-semibold'
                    : 'border-[var(--sl-border)] text-[var(--sl-ink-muted)]'
                }`}
              >
                entity + base_expression
              </button>
            </div>
          )}

          {(type === 'atomic' || (type === 'derived' && derivedMode === 'base_expression')) && (
            <div>
              <label
                htmlFor="metric-entity-select"
                className="block text-[10px] font-semibold uppercase text-[var(--sl-ink-muted)] mb-0.5"
              >
                {t('models.metricEntityLabel')}
              </label>
              <select
                id="metric-entity-select"
                value={entity}
                onChange={(e) => setEntity(e.target.value)}
                className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs font-mono"
              >
                <option value="">{t('models.relSelectColumn')}</option>
                {entities.map((ent) => (
                  <option key={ent.name} value={ent.name}>
                    {ent.name}
                  </option>
                ))}
              </select>
            </div>
          )}

          {(type === 'atomic' || type === 'composite') && (
            <div>
              <label
                htmlFor="metric-expression-input"
                className="block text-[10px] font-semibold uppercase text-[var(--sl-ink-muted)] mb-0.5"
              >
                {t('models.metricExpressionLabel')}
              </label>
              <input
                id="metric-expression-input"
                type="text"
                value={expression}
                onChange={(e) => setExpression(e.target.value)}
                placeholder={type === 'atomic' ? 'SUM(amount)' : 'total_revenue / order_count'}
                className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs font-mono"
              />
            </div>
          )}

          {type === 'derived' && derivedMode === 'base_metric' && (
            <div>
              <label
                htmlFor="metric-base-metric-input"
                className="block text-[10px] font-semibold uppercase text-[var(--sl-ink-muted)] mb-0.5"
              >
                {t('models.metricBaseMetricLabel')}
              </label>
              <input
                id="metric-base-metric-input"
                type="text"
                list="metric-base-options"
                value={baseMetric}
                onChange={(e) => setBaseMetric(e.target.value)}
                className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs font-mono"
              />
              <datalist id="metric-base-options">
                {metrics
                  .filter((m) => m.name !== name)
                  .map((m) => (
                    <option key={m.name} value={m.name} />
                  ))}
              </datalist>
            </div>
          )}

          {type === 'derived' && derivedMode === 'base_expression' && (
            <div>
              <label
                htmlFor="metric-base-expr-input"
                className="block text-[10px] font-semibold uppercase text-[var(--sl-ink-muted)] mb-0.5"
              >
                {t('models.metricBaseExprLabel')}
              </label>
              <input
                id="metric-base-expr-input"
                type="text"
                value={baseExpression}
                onChange={(e) => setBaseExpression(e.target.value)}
                placeholder="SUM(amount)"
                className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs font-mono"
              />
            </div>
          )}

          {type === 'derived' && (
            <div>
              <label
                htmlFor="metric-filters-input"
                className="block text-[10px] font-semibold uppercase text-[var(--sl-ink-muted)] mb-0.5"
              >
                {t('models.metricFiltersLabel')}
              </label>
              <textarea
                id="metric-filters-input"
                rows={2}
                value={filtersText}
                onChange={(e) => setFiltersText(e.target.value)}
                placeholder="customers.tier = 'VIP'"
                className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs font-mono"
              />
            </div>
          )}

          <div className="grid grid-cols-2 gap-2">
            <div>
              <label
                htmlFor="metric-display-name"
                className="block text-[10px] font-semibold uppercase text-[var(--sl-ink-muted)] mb-0.5"
              >
                {t('models.displayNameLabel')}
              </label>
              <input
                id="metric-display-name"
                type="text"
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
                className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs"
              />
            </div>
            <div>
              <label
                htmlFor="metric-unit-input"
                className="block text-[10px] font-semibold uppercase text-[var(--sl-ink-muted)] mb-0.5"
              >
                {t('models.metricUnitLabel')}
              </label>
              <input
                id="metric-unit-input"
                type="text"
                value={unit}
                onChange={(e) => setUnit(e.target.value)}
                placeholder="USD"
                className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs font-mono"
              />
            </div>
          </div>

          <label className="flex items-center gap-2 text-xs cursor-pointer">
            <input
              type="checkbox"
              checked={nonAdditive}
              onChange={(e) => setNonAdditive(e.target.checked)}
            />
            <span>{t('models.badgeNonAdditive')}</span>
          </label>

          {error && (
            <div role="alert" className="text-xs font-mono text-[var(--sl-crimson)]">
              {error}
            </div>
          )}

          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setFormOpen(false)}
              className="px-2.5 py-1 rounded border border-[var(--sl-border-strong)] text-xs"
            >
              {t('common.cancel')}
            </button>
            <button
              type="submit"
              data-testid="save-metric-btn"
              className="px-3 py-1 rounded bg-[var(--sl-accent)] text-white dark:text-[#0C1014] text-xs font-semibold"
            >
              {t('common.save')}
            </button>
          </div>
        </form>
      )}

      {metrics.length === 0 ? (
        <div className="text-xs text-[var(--sl-ink-muted)]">{t('models.inspectorNoMetrics')}</div>
      ) : (
        <div className="space-y-3">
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
                        <div className="flex items-center justify-between gap-2">
                          <div className="flex items-center gap-1.5 flex-wrap min-w-0">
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
                          <div className="flex items-center gap-1 shrink-0">
                            {metric.entity && (
                              <span className="font-mono text-[10px] text-[var(--sl-ink-subtle)] mr-1">
                                {metric.entity}
                              </span>
                            )}
                            <button
                              type="button"
                              aria-label={`${t('common.edit')} ${metric.name}`}
                              onClick={() => openEdit(metric)}
                              className="p-1 text-[var(--sl-ink-subtle)] hover:text-[var(--sl-accent)]"
                            >
                              <Edit2 className="w-3 h-3" />
                            </button>
                            <button
                              type="button"
                              aria-label={`${t('common.delete')} ${metric.name}`}
                              onClick={() => onRemoveMetric(metric.name)}
                              className="p-1 text-[var(--sl-ink-subtle)] hover:text-[var(--sl-crimson)]"
                            >
                              <Trash2 className="w-3 h-3" />
                            </button>
                          </div>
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
    </div>
  );
}

interface GlossaryEditorSectionProps {
  glossary: ParsedGlossaryEntry[];
  metrics: ParsedMetric[];
  onSaveGlossary: (originalTerm: string | null, input: GlossaryInput) => void;
  onRemoveGlossary: (term: string) => void;
}

export function GlossaryEditorSection({
  glossary,
  metrics,
  onSaveGlossary,
  onRemoveGlossary,
}: GlossaryEditorSectionProps) {
  const { t } = useI18n();
  const [formOpen, setFormOpen] = useState(false);
  const [editingOriginal, setEditingOriginal] = useState<string | null>(null);
  const [term, setTerm] = useState('');
  const [synonymsInput, setSynonymsInput] = useState('');
  const [mappedMetricsInput, setMappedMetricsInput] = useState('');
  const [definition, setDefinition] = useState('');

  function openNew() {
    setEditingOriginal(null);
    setTerm('');
    setSynonymsInput('');
    setMappedMetricsInput('');
    setDefinition('');
    setFormOpen(true);
  }

  function openEdit(entry: ParsedGlossaryEntry) {
    setEditingOriginal(entry.term);
    setTerm(entry.term);
    setSynonymsInput(entry.synonyms.join(', '));
    setMappedMetricsInput(entry.mappedMetrics.join(', '));
    setDefinition(entry.definition ?? '');
    setFormOpen(true);
  }

  function handleSubmit(e: FormEvent) {
    e.preventDefault();
    if (!term.trim()) return;
    onSaveGlossary(editingOriginal, {
      term: term.trim(),
      synonyms: synonymsInput
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean),
      mappedMetrics: mappedMetricsInput
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean),
      definition: definition.trim() || null,
    });
    setFormOpen(false);
  }

  return (
    <div data-testid="inspector-glossary-panel" className="space-y-3">
      <div className="flex items-center justify-between">
        <span className="inline-flex items-center gap-1.5 text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
          <BookOpen className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
          <span>
            {t('models.inspectorGlossary')} ({glossary.length})
          </span>
        </span>
        <button
          type="button"
          data-testid="add-glossary-btn"
          onClick={openNew}
          className="inline-flex items-center gap-1 px-2 py-1 rounded border border-[var(--sl-accent)] bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] text-[11px] font-semibold hover:bg-[var(--sl-accent)] hover:text-white dark:hover:text-[#0C1014] transition-colors"
        >
          <Plus className="w-3 h-3" />
          <span>{t('models.addGlossaryButton')}</span>
        </button>
      </div>

      {formOpen && (
        <form
          data-testid="glossary-editor-form"
          onSubmit={handleSubmit}
          className="rounded-lg border border-[var(--sl-accent)]/45 bg-[var(--sl-bg)] p-3 space-y-2.5"
        >
          <div className="flex items-center justify-between">
            <span className="text-xs font-bold text-[var(--sl-ink)]">
              {editingOriginal ? `${t('common.edit')}: ${editingOriginal}` : t('models.addGlossaryButton')}
            </span>
            <button
              type="button"
              onClick={() => setFormOpen(false)}
              aria-label={t('common.close')}
              className="p-0.5 text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>

          <div>
            <label
              htmlFor="glossary-term-input"
              className="block text-[10px] font-semibold uppercase text-[var(--sl-ink-muted)] mb-0.5"
            >
              {t('models.glossaryTermLabel')}
            </label>
            <input
              id="glossary-term-input"
              type="text"
              value={term}
              onChange={(e) => setTerm(e.target.value)}
              placeholder="GMV"
              className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs font-semibold"
            />
          </div>

          <div>
            <label
              htmlFor="glossary-synonyms-input"
              className="block text-[10px] font-semibold uppercase text-[var(--sl-ink-muted)] mb-0.5"
            >
              {t('models.glossarySynonymsLabel')}
            </label>
            <input
              id="glossary-synonyms-input"
              type="text"
              value={synonymsInput}
              onChange={(e) => setSynonymsInput(e.target.value)}
              placeholder="Gross Merchandise Value, Total Sales"
              className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs"
            />
          </div>

          <div>
            <label
              htmlFor="glossary-metrics-input"
              className="block text-[10px] font-semibold uppercase text-[var(--sl-ink-muted)] mb-0.5"
            >
              {t('models.glossaryMetricsLabel')}
            </label>
            <input
              id="glossary-metrics-input"
              type="text"
              list="glossary-metric-options"
              value={mappedMetricsInput}
              onChange={(e) => setMappedMetricsInput(e.target.value)}
              placeholder={metrics[0]?.name ?? 'total_revenue'}
              className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs font-mono"
            />
            <datalist id="glossary-metric-options">
              {metrics.map((m) => (
                <option key={m.name} value={m.name} />
              ))}
            </datalist>
          </div>

          <div>
            <label
              htmlFor="glossary-definition-input"
              className="block text-[10px] font-semibold uppercase text-[var(--sl-ink-muted)] mb-0.5"
            >
              {t('models.descriptionLabel')}
            </label>
            <textarea
              id="glossary-definition-input"
              rows={2}
              value={definition}
              onChange={(e) => setDefinition(e.target.value)}
              className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs"
            />
          </div>

          <div className="flex justify-end gap-2">
            <button
              type="button"
              onClick={() => setFormOpen(false)}
              className="px-2.5 py-1 rounded border border-[var(--sl-border-strong)] text-xs"
            >
              {t('common.cancel')}
            </button>
            <button
              type="submit"
              data-testid="save-glossary-btn"
              className="px-3 py-1 rounded bg-[var(--sl-accent)] text-white dark:text-[#0C1014] text-xs font-semibold"
            >
              {t('common.save')}
            </button>
          </div>
        </form>
      )}

      {glossary.length === 0 ? (
        <div className="text-xs text-[var(--sl-ink-muted)]">{t('models.inspectorNoGlossary')}</div>
      ) : (
        <div className="space-y-1.5">
          {glossary.map((entry) => (
            <div
              key={entry.term}
              data-testid={`inspector-glossary-${entry.term}`}
              className="rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] px-3 py-2 text-xs space-y-1"
            >
              <div className="flex items-start justify-between gap-2">
                <div className="flex flex-wrap items-center gap-1.5">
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
                <div className="flex items-center gap-1 shrink-0">
                  <button
                    type="button"
                    aria-label={`${t('common.edit')} ${entry.term}`}
                    onClick={() => openEdit(entry)}
                    className="p-1 text-[var(--sl-ink-subtle)] hover:text-[var(--sl-accent)]"
                  >
                    <Edit2 className="w-3 h-3" />
                  </button>
                  <button
                    type="button"
                    aria-label={`${t('common.delete')} ${entry.term}`}
                    onClick={() => onRemoveGlossary(entry.term)}
                    className="p-1 text-[var(--sl-ink-subtle)] hover:text-[var(--sl-crimson)]"
                  >
                    <Trash2 className="w-3 h-3" />
                  </button>
                </div>
              </div>
              {entry.mappedMetrics.length > 0 && (
                <div className="font-mono text-[10px] text-[var(--sl-accent)]">
                  → {entry.mappedMetrics.join(', ')}
                </div>
              )}
              {entry.definition && (
                <p className="text-[11px] text-[var(--sl-ink-muted)]">{entry.definition}</p>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
