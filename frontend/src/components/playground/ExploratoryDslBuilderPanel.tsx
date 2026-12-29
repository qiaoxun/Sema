import { useEffect, useId, useMemo, useState } from 'react';
import { AlertCircle, Code2, Eye, FormInput, Play, Plus, Trash2 } from 'lucide-react';
import { useI18n } from '../../lib/i18n';
import './ExploratoryDslBuilderPanel.css';
import type {
  ExploratoryAggregationFunction,
  ExploratoryQueryDSL,
  FilterConditionDSL,
  TimeGranularity,
} from '../../lib/agentApi';
import type { ExploratoryMetadataModel } from '../../lib/api';

interface Props {
  dsl: ExploratoryQueryDSL;
  onChange: (dsl: ExploratoryQueryDSL) => void;
  onExecute: (dsl: ExploratoryQueryDSL, dryRun: boolean) => void;
  isExecuting: boolean;
  metadata: ExploratoryMetadataModel | null | undefined;
}

type Mode = 'visual' | 'json';
const allFilterOperators: FilterConditionDSL['operator'][] = [
  'eq', 'neq', 'in', 'not_in', 'gt', 'gte', 'lt', 'lte', 'between', 'like', 'is_null', 'is_not_null',
];
const havingOperators: FilterConditionDSL['operator'][] = ['eq', 'neq', 'gt', 'gte', 'lt', 'lte', 'between'];
const granularities: TimeGranularity[] = ['day', 'week', 'month', 'quarter', 'year', 'hour', 'raw', 'none'];

function cloneDsl(dsl: ExploratoryQueryDSL): ExploratoryQueryDSL {
  return JSON.parse(JSON.stringify(dsl)) as ExploratoryQueryDSL;
}

function formatFilterValue(value: unknown): string {
  if (value === undefined || value === null) return '';
  if (typeof value === 'string') return value;
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}

function parseFilterValue(raw: string, operator: FilterConditionDSL['operator']): unknown {
  if (operator === 'is_null' || operator === 'is_not_null') return undefined;
  const trimmed = raw.trim();
  if (!trimmed) return '';
  if (trimmed.startsWith('[') || trimmed === 'true' || trimmed === 'false' || /^[+-]?\d+(\.\d+)?$/.test(trimmed)) {
    try {
      return JSON.parse(trimmed);
    } catch {
      // fall through to string or CSV parsing
    }
  }
  if (operator === 'in' || operator === 'not_in' || operator === 'between') {
    return trimmed.split(',').map((item) => {
      const part = item.trim();
      if (part === 'true' || part === 'false' || /^[+-]?\d+(\.\d+)?$/.test(part)) {
        try { return JSON.parse(part); } catch { return part; }
      }
      return part;
    }).filter((item) => item !== '');
  }
  return raw;
}

function normalizeFilterForSubmit(filter: FilterConditionDSL): FilterConditionDSL {
  const base: FilterConditionDSL = { field: filter.field.trim(), operator: filter.operator };
  if (filter.operator !== 'is_null' && filter.operator !== 'is_not_null') {
    base.value = typeof filter.value === 'string' ? parseFilterValue(filter.value, filter.operator) : filter.value;
  }
  return base;
}

function compatibleFunctions(metadata: ExploratoryMetadataModel | null | undefined, domain: string, root: string, field: string | null): ExploratoryAggregationFunction[] {
  if (!field) return ['count_rows'];
  const baseName = field.includes('.') ? field.slice(field.lastIndexOf('.') + 1) : field;
  const entity = metadata?.domains.find((item) => item.domain === domain)?.entities.find((item) => item.name === root);
  const capability = [...(entity?.dimensions ?? []), ...(entity?.measures ?? [])].find((item) => item.name === baseName);
  const allowed = new Set<ExploratoryAggregationFunction>(['count_non_null', 'count_distinct', 'sum', 'avg', 'min', 'max']);
  return (capability?.functions ?? []).filter((item): item is ExploratoryAggregationFunction => allowed.has(item as ExploratoryAggregationFunction));
}

export function ExploratoryDslBuilderPanel({ dsl, onChange, onExecute, isExecuting, metadata }: Props) {
  const { t } = useI18n();
  const errorId = useId();
  const [mode, setMode] = useState<Mode>('visual');
  const [raw, setRaw] = useState(() => JSON.stringify(dsl, null, 2));
  const [jsonError, setJsonError] = useState<string | null>(null);
  useEffect(() => setRaw(JSON.stringify(dsl, null, 2)), [dsl]);

  const metadataAvailable = Boolean(metadata?.domains.length);
  const domain = metadata?.domains.find((item) => item.domain === dsl.domain) ?? metadata?.domains[0];
  const roots = domain?.entities ?? [];
  const root = roots.find((item) => item.name === dsl.root_entity);
  const fieldOptions = useMemo(() => [...(root?.dimensions ?? []), ...(root?.measures ?? [])], [root]);
  const update = (fn: (next: ExploratoryQueryDSL) => void) => { const next = cloneDsl(dsl); fn(next); onChange(next); };
  const parseRaw = (): ExploratoryQueryDSL | null => {
    try {
      const parsed = JSON.parse(raw) as ExploratoryQueryDSL;
      if (!parsed.domain || !parsed.root_entity || !parsed.purpose || !Array.isArray(parsed.aggregations) || parsed.aggregations.length === 0) throw new Error(t('playground.exp.validationRequired'));
      setJsonError(null); onChange(parsed); return parsed;
    } catch (error) { setJsonError(error instanceof Error ? error.message : t('playground.exp.invalidJson')); return null; }
  };
  const execute = (dryRun: boolean) => {
    if (!metadataAvailable) return;
    if (mode === 'json') {
      const candidate = parseRaw();
      if (candidate) onExecute({ ...candidate, dry_run: dryRun }, dryRun);
      return;
    }
    const candidate: ExploratoryQueryDSL = {
      ...dsl,
      aggregations: dsl.aggregations.map((agg) => ({
        ...agg,
        filters: (agg.filters ?? []).filter((f) => f.field.trim()).map(normalizeFilterForSubmit),
      })),
      filters: (dsl.filters ?? []).filter((f) => f.field.trim()).map(normalizeFilterForSubmit),
      having: (dsl.having ?? []).filter((f) => f.field.trim()).map(normalizeFilterForSubmit),
      dry_run: dryRun,
    };
    onExecute(candidate, dryRun);
  };
  const addFilter = (key: 'filters' | 'having') => update((next) => { next[key] = [...(next[key] ?? []), { field: '', operator: 'eq', value: '' }]; });

  return (
    <section className="exp-builder sl-card rounded-lg overflow-hidden" data-testid="exploratory-builder-panel">
      <header className="flex flex-wrap items-center justify-between gap-3 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] px-4 py-3">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <span className="rounded bg-[var(--sl-accent-soft)] px-2 py-0.5 font-mono text-[11px] font-semibold text-[var(--sl-accent)]">DSL</span>
            <h3 className="text-sm font-bold tracking-tight">{t('playground.exploratoryMode')}</h3>
          </div>
          <p className="mt-1 text-xs text-[var(--sl-ink-muted)]">{t('playground.exp.subtitle')}</p>
        </div>
        <div role="group" aria-label={t('playground.exp.editorModeAria')} className="exp-switch">
          {(['visual', 'json'] as const).map((item) => (
            <button key={item} type="button" data-testid={`exploratory-mode-${item}`} aria-pressed={mode === item} onClick={() => setMode(item)}>
              {item === 'visual' ? <FormInput /> : <Code2 />}
              {item === 'visual' ? t('playground.dslModeVisual') : t('playground.dslModeJson')}
            </button>
          ))}
        </div>
      </header>
      <div className="space-y-4 p-4">
        {!metadataAvailable && (
          <p role="status" data-testid="exploratory-metadata-unavailable" className="exp-notice bg-[var(--sl-amber-soft)] text-[var(--sl-amber)]">
            <AlertCircle />{t('playground.exp.metadataUnavailable')}
          </p>
        )}
        {mode === 'json' ? <>
          <label>{t('playground.exp.jsonLabel')}
            <textarea data-testid="exploratory-json-input" value={raw} spellCheck={false} aria-invalid={!!jsonError}
              aria-describedby={jsonError ? errorId : undefined} className="min-h-72 resize-y"
              onChange={(event) => { setRaw(event.target.value); setJsonError(null); }} />
          </label>
          {jsonError && <p id={errorId} data-testid="exploratory-json-error" role="alert" className="exp-notice bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)]"><AlertCircle />{jsonError}</p>}
        </> : <>
          <section>
            <h4>{t('playground.exp.sourceHeading')}</h4>
            <div className="exp-grid">
              <label>{t('playground.exp.domainLabel')}
                <select value={dsl.domain} onChange={(event) => update((next) => { next.domain = event.target.value; next.root_entity = metadata?.domains.find((item) => item.domain === event.target.value)?.entities[0]?.name ?? ''; next.aggregations = next.aggregations.map((agg) => agg.field ? { ...agg, field: null, function: 'count_rows' } : agg); })}><option value="">{t('playground.exp.selectDomain')}</option>{metadata?.domains.map((item) => <option key={item.domain} value={item.domain}>{item.domain}</option>)}</select>
              </label>
              <label>{t('playground.exp.rootEntityLabel')}
                <select data-testid="exploratory-root-entity" value={dsl.root_entity} onChange={(event) => update((next) => { next.root_entity = event.target.value; next.aggregations = next.aggregations.map((agg) => agg.field ? { ...agg, field: null, function: 'count_rows' } : agg); })}><option value="">{t('playground.exp.selectRoot')}</option>{roots.map((item) => <option key={item.name} value={item.name}>{item.name}</option>)}</select>
              </label>
            </div>
          </section>
          <section>
            <h4>{t('playground.exp.purposeHeading')}</h4>
            <div className="exp-grid">
              <label>{t('playground.exp.userQuestionLabel')}
                <input value={dsl.purpose.user_question} onChange={(event) => update((next) => { next.purpose.user_question = event.target.value; })} />
              </label>
              <label>{t('playground.exp.reasonLabel')}
                <input value={dsl.purpose.reason} onChange={(event) => update((next) => { next.purpose.reason = event.target.value; })} />
              </label>
              <label className="exp-wide">{t('playground.exp.consideredMetricsLabel')}
                <input value={dsl.purpose.considered_metrics.join(', ')} onChange={(event) => update((next) => { next.purpose.considered_metrics = event.target.value.split(',').map((item) => item.trim()).filter(Boolean); })} />
              </label>
            </div>
          </section>
          <section className="space-y-2">
            <div className="exp-section-head">
              <h4>{t('playground.exp.aggregationsHeading')}</h4>
              <button type="button" className="exp-secondary" onClick={() => update((next) => { next.aggregations.push({ function: 'count_rows', field: null, alias: `aggregate_${next.aggregations.length + 1}`, filters: [] }); })}><Plus />{t('playground.exp.addAggregation')}</button>
            </div>
            {!dsl.aggregations.length && <p className="exp-empty">{t('playground.exp.emptyAggregations')}</p>}
            {dsl.aggregations.map((aggregate, index) => {
              const allowed = compatibleFunctions(metadata, dsl.domain, dsl.root_entity, aggregate.field);
              const qualifiedValue = aggregate.field && !aggregate.field.includes('.') && root
                ? `${root.name}.${aggregate.field}`
                : (aggregate.field ?? '');
              return <div key={index} data-testid={`exploratory-aggregate-${index}`} className="space-y-2 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] p-2.5">
                <div className="exp-row exp-aggregation border-0 p-0">
                  <label>{t('playground.exp.fieldLabel')}
                    <select value={qualifiedValue} onChange={(event) => update((next) => { const value = event.target.value || null; next.aggregations[index].field = value; next.aggregations[index].function = value ? (compatibleFunctions(metadata, next.domain, next.root_entity, value)[0] as ExploratoryAggregationFunction ?? 'count_non_null') : 'count_rows'; })}><option value="">{t('playground.exp.countRows')}</option>{fieldOptions.map((field) => { const qualified = root ? `${root.name}.${field.name}` : field.name; return <option key={qualified} value={qualified}>{qualified}</option>; })}</select>
                  </label>
                  <label>{t('playground.exp.functionLabel')}
                    <select value={aggregate.function} onChange={(event) => update((next) => { next.aggregations[index].function = event.target.value as ExploratoryAggregationFunction; })}>{(aggregate.field ? allowed : ['count_rows']).map((item) => <option key={item}>{item}</option>)}</select>
                  </label>
                  <label>{t('playground.exp.aliasLabel')}
                    <input aria-label={t('playground.exp.aliasAria').replace('{index}', String(index + 1))} value={aggregate.alias} onChange={(event) => update((next) => { next.aggregations[index].alias = event.target.value; })} />
                  </label>
                  <button type="button" className="exp-remove" onClick={() => update((next) => { next.aggregations = next.aggregations.filter((_, itemIndex) => itemIndex !== index); })}><Trash2 />{t('playground.exp.remove')}</button>
                </div>
                <FilterEditor
                  compact
                  title={t('playground.exp.aggregationFiltersTitle').replace('{index}', String(index + 1))}
                  operators={allFilterOperators}
                  items={aggregate.filters ?? []}
                  onAdd={() => update((next) => { next.aggregations[index].filters = [...(next.aggregations[index].filters ?? []), { field: '', operator: 'eq', value: '' }]; })}
                  onChange={(items) => update((next) => { next.aggregations[index].filters = items; })}
                />
              </div>;
            })}
          </section>
          <section>
            <h4>{t('playground.exp.groupingHeading')}</h4>
            <div className="exp-grid">
              <label>{t('playground.exp.dimensionsLabel')}
                <input value={(dsl.dimensions ?? []).join(', ')} onChange={(event) => update((next) => { next.dimensions = event.target.value.split(',').map((item) => item.trim()).filter(Boolean); })} />
              </label>
              <label>{t('playground.exp.timeDimensionLabel')}
                <input placeholder={t('playground.exp.timeDimensionPlaceholder')} value={dsl.time_dimension?.name ?? ''} onChange={(event) => update((next) => { const name = event.target.value.trim(); next.time_dimension = name ? { name, granularity: next.time_dimension?.granularity ?? 'day', date_range: next.time_dimension?.date_range ?? null } : null; })} />
              </label>
              {dsl.time_dimension?.name && <>
                <label>{t('playground.dslGranularityLabel')}
                  <select value={dsl.time_dimension.granularity ?? 'day'} onChange={(event) => update((next) => { if (next.time_dimension) next.time_dimension.granularity = event.target.value as TimeGranularity; })}>
                    {granularities.map((g) => <option key={g} value={g}>{g}</option>)}
                  </select>
                </label>
                <div className="grid grid-cols-2 gap-2">
                  <label>{t('playground.dslDateStartLabel')}
                    <input type="date" value={dsl.time_dimension.date_range?.[0] ?? ''} onChange={(event) => update((next) => { if (!next.time_dimension) return; const start = event.target.value; const end = next.time_dimension.date_range?.[1] ?? ''; next.time_dimension.date_range = start && end ? [start, end] : start ? [start, ''] : null; })} />
                  </label>
                  <label>{t('playground.dslDateEndLabel')}
                    <input type="date" value={dsl.time_dimension.date_range?.[1] ?? ''} onChange={(event) => update((next) => { if (!next.time_dimension) return; const start = next.time_dimension.date_range?.[0] ?? ''; const end = event.target.value; next.time_dimension.date_range = start && end ? [start, end] : end ? ['', end] : null; })} />
                  </label>
                </div>
              </>}
            </div>
          </section>
          <FilterEditor title={t('playground.exp.topLevelFiltersTitle')} operators={allFilterOperators} items={dsl.filters ?? []} onAdd={() => addFilter('filters')} onChange={(items) => update((next) => { next.filters = items; })} />
          <FilterEditor title={t('playground.exp.havingTitle')} operators={havingOperators} items={dsl.having ?? []} onAdd={() => addFilter('having')} onChange={(items) => update((next) => { next.having = items; })} />
          <section>
            <h4>{t('playground.exp.optionsHeading')}</h4>
            <div className="exp-grid">
              <label>{t('playground.exp.joinHintsLabel')}
                <input value={JSON.stringify(dsl.join_hints ?? {})} onChange={(event) => { try { const hints = JSON.parse(event.target.value) as Record<string, string>; update((next) => { next.join_hints = hints; }); } catch { /* retain previous safe value */ } }} />
              </label>
              <label>{t('playground.exp.orderByLabel')}
                <input value={(dsl.order_by ?? []).map((item) => `${item.field}:${item.direction}`).join(', ')} onChange={(event) => update((next) => { next.order_by = event.target.value.split(',').map((item) => item.trim()).filter(Boolean).map((item) => { const [field, direction] = item.split(':'); return { field, direction: direction === 'asc' ? 'asc' : 'desc' }; }); })} />
              </label>
              <label>{t('playground.dslLimitLabel')}
                <input type="number" min="1" max="5000" value={dsl.limit ?? 500} onChange={(event) => update((next) => { next.limit = Math.max(1, Math.min(5000, Number(event.target.value) || 500)); })} />
              </label>
            </div>
          </section>
        </>}
        <footer aria-busy={isExecuting} className="flex flex-wrap justify-end gap-2.5 border-t border-[var(--sl-border)] pt-3">
          <button type="button" className="exp-secondary" data-testid="exploratory-dry-run-btn" disabled={isExecuting || !metadataAvailable} onClick={() => execute(true)}><Eye />{t('playground.exp.dryRun')}</button>
          <button type="button" className="exp-primary bg-[var(--sl-accent)] text-white dark:text-[#0C1014]" data-testid="exploratory-execute-btn" disabled={isExecuting || !metadataAvailable} onClick={() => execute(false)}><Play />{isExecuting ? t('playground.dslExecutingBtn') : t('playground.exp.execute')}</button>
        </footer>
      </div>
    </section>
  );
}

function FilterEditor({
  title,
  operators,
  items,
  onAdd,
  onChange,
  compact = false,
}: {
  title: string;
  operators: FilterConditionDSL['operator'][];
  items: FilterConditionDSL[];
  onAdd: () => void;
  onChange: (items: FilterConditionDSL[]) => void;
  compact?: boolean;
}) {
  const { t } = useI18n();
  return (
    <section className={compact ? 'space-y-1.5 border-t border-[var(--sl-border)] pt-2' : 'space-y-2'} aria-label={title}>
      <div className="exp-section-head">
        <h4>{title}</h4>
        <button type="button" className="exp-secondary" onClick={onAdd}><Plus />{t('playground.exp.addFilter')}</button>
      </div>
      {!items.length && !compact && <p className="exp-empty">{t('playground.resultNoAppliedFilters')}</p>}
      {items.map((item, index) => {
        const valueless = item.operator === 'is_null' || item.operator === 'is_not_null';
        return <div className="exp-row exp-aggregation" key={index}>
          <label>{t('playground.exp.fieldOrAliasLabel')}
            <input value={item.field} placeholder={t('playground.exp.fieldOrAliasPlaceholder')} onChange={(event) => onChange(items.map((current, currentIndex) => currentIndex === index ? { ...current, field: event.target.value } : current))} />
          </label>
          <label>{t('playground.exp.operatorLabel')}
            <select value={item.operator} onChange={(event) => onChange(items.map((current, currentIndex) => currentIndex === index ? { ...current, operator: event.target.value as FilterConditionDSL['operator'] } : current))}>{operators.map((operator) => <option key={operator}>{operator}</option>)}</select>
          </label>
          <label>{t('playground.exp.valueLabel')}
            <input disabled={valueless} value={valueless ? '' : formatFilterValue(item.value)} placeholder={valueless ? t('playground.exp.valueNotApplicable') : t('playground.exp.valuePlaceholder')} onChange={(event) => onChange(items.map((current, currentIndex) => currentIndex === index ? { ...current, value: event.target.value } : current))} />
          </label>
          <button type="button" className="exp-remove" onClick={() => onChange(items.filter((_, currentIndex) => currentIndex !== index))}><Trash2 />{t('playground.exp.remove')}</button>
        </div>;
      })}
    </section>
  );
}
