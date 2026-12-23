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

function useCopy() {
  const { locale } = useI18n();
  return (english: string, chinese: string) => locale === 'zh-CN' ? chinese : english;
}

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
  const copy = useCopy();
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
      if (!parsed.domain || !parsed.root_entity || !parsed.purpose || !Array.isArray(parsed.aggregations) || parsed.aggregations.length === 0) throw new Error(copy('A domain, root entity, purpose, and aggregation are required.', '请填写语义域、根实体、查询目的和至少一项聚合。'));
      setJsonError(null); onChange(parsed); return parsed;
    } catch (error) { setJsonError(error instanceof Error ? error.message : copy('Invalid JSON.', 'JSON 格式无效。')); return null; }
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
            <h3 className="text-sm font-bold tracking-tight">{copy('Exploratory Aggregation', '探索性聚合')}</h3>
          </div>
          <p className="mt-1 text-xs text-[var(--sl-ink-muted)]">{copy('Ad hoc calculations are always unverified.', '即席计算结果均未经验证。')}</p>
        </div>
        <div role="group" aria-label={copy('Editor mode', '编辑模式')} className="exp-switch">
          {(['visual', 'json'] as const).map((item) => (
            <button key={item} type="button" data-testid={`exploratory-mode-${item}`} aria-pressed={mode === item} onClick={() => setMode(item)}>
              {item === 'visual' ? <FormInput /> : <Code2 />}
              {item === 'visual' ? copy('Visual', '表单构建') : copy('Raw JSON', 'JSON 源码')}
            </button>
          ))}
        </div>
      </header>
      <div className="space-y-4 p-4">
        {!metadataAvailable && (
          <p role="status" data-testid="exploratory-metadata-unavailable" className="exp-notice bg-[var(--sl-amber-soft)] text-[var(--sl-amber)]">
            <AlertCircle />{copy('Exploration is unavailable because authorized discovery metadata was not returned.', '未获取到有权访问的元数据，暂时无法执行探索性查询。')}
          </p>
        )}
        {mode === 'json' ? <>
          <label>{copy('Exploratory query JSON', '探索性查询 JSON')}
            <textarea data-testid="exploratory-json-input" value={raw} spellCheck={false} aria-invalid={!!jsonError}
              aria-describedby={jsonError ? errorId : undefined} className="min-h-72 resize-y"
              onChange={(event) => { setRaw(event.target.value); setJsonError(null); }} />
          </label>
          {jsonError && <p id={errorId} data-testid="exploratory-json-error" role="alert" className="exp-notice bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)]"><AlertCircle />{jsonError}</p>}
        </> : <>
          <section>
            <h4>{copy('Source', '数据来源')}</h4>
            <div className="exp-grid">
              <label>{copy('Domain', '语义域')}
                <select value={dsl.domain} onChange={(event) => update((next) => { next.domain = event.target.value; next.root_entity = metadata?.domains.find((item) => item.domain === event.target.value)?.entities[0]?.name ?? ''; next.aggregations = next.aggregations.map((agg) => agg.field ? { ...agg, field: null, function: 'count_rows' } : agg); })}><option value="">{copy('Select domain', '选择语义域')}</option>{metadata?.domains.map((item) => <option key={item.domain} value={item.domain}>{item.domain}</option>)}</select>
              </label>
              <label>{copy('Root entity', '根实体')}
                <select data-testid="exploratory-root-entity" value={dsl.root_entity} onChange={(event) => update((next) => { next.root_entity = event.target.value; next.aggregations = next.aggregations.map((agg) => agg.field ? { ...agg, field: null, function: 'count_rows' } : agg); })}><option value="">{copy('Select root', '选择根实体')}</option>{roots.map((item) => <option key={item.name} value={item.name}>{item.name}</option>)}</select>
              </label>
            </div>
          </section>
          <section>
            <h4>{copy('Query purpose', '查询目的')}</h4>
            <div className="exp-grid">
              <label>{copy('User question', '用户问题')}
                <input value={dsl.purpose.user_question} onChange={(event) => update((next) => { next.purpose.user_question = event.target.value; })} />
              </label>
              <label>{copy('Reason', '原因')}
                <input value={dsl.purpose.reason} onChange={(event) => update((next) => { next.purpose.reason = event.target.value; })} />
              </label>
              <label className="exp-wide">{copy('Considered governed metrics (comma separated)', '已考虑的受治理指标（以逗号分隔）')}
                <input value={dsl.purpose.considered_metrics.join(', ')} onChange={(event) => update((next) => { next.purpose.considered_metrics = event.target.value.split(',').map((item) => item.trim()).filter(Boolean); })} />
              </label>
            </div>
          </section>
          <section className="space-y-2">
            <div className="exp-section-head">
              <h4>{copy('Aggregations', '聚合')}</h4>
              <button type="button" className="exp-secondary" onClick={() => update((next) => { next.aggregations.push({ function: 'count_rows', field: null, alias: `aggregate_${next.aggregations.length + 1}`, filters: [] }); })}><Plus />{copy('Add aggregation', '添加聚合')}</button>
            </div>
            {!dsl.aggregations.length && <p className="exp-empty">{copy('Add an aggregation to define the calculation.', '添加聚合以定义计算方式。')}</p>}
            {dsl.aggregations.map((aggregate, index) => {
              const allowed = compatibleFunctions(metadata, dsl.domain, dsl.root_entity, aggregate.field);
              const qualifiedValue = aggregate.field && !aggregate.field.includes('.') && root
                ? `${root.name}.${aggregate.field}`
                : (aggregate.field ?? '');
              return <div key={index} data-testid={`exploratory-aggregate-${index}`} className="space-y-2 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] p-2.5">
                <div className="exp-row exp-aggregation border-0 p-0">
                  <label>{copy('Field', '字段')}
                    <select value={qualifiedValue} onChange={(event) => update((next) => { const value = event.target.value || null; next.aggregations[index].field = value; next.aggregations[index].function = value ? (compatibleFunctions(metadata, next.domain, next.root_entity, value)[0] as ExploratoryAggregationFunction ?? 'count_non_null') : 'count_rows'; })}><option value="">{copy('count rows', '统计行数')}</option>{fieldOptions.map((field) => { const qualified = root ? `${root.name}.${field.name}` : field.name; return <option key={qualified} value={qualified}>{qualified}</option>; })}</select>
                  </label>
                  <label>{copy('Function', '函数')}
                    <select value={aggregate.function} onChange={(event) => update((next) => { next.aggregations[index].function = event.target.value as ExploratoryAggregationFunction; })}>{(aggregate.field ? allowed : ['count_rows']).map((item) => <option key={item}>{item}</option>)}</select>
                  </label>
                  <label>{copy('Alias', '别名')}
                    <input aria-label={copy(`Aggregation ${index + 1} alias`, `聚合 ${index + 1} 的别名`)} value={aggregate.alias} onChange={(event) => update((next) => { next.aggregations[index].alias = event.target.value; })} />
                  </label>
                  <button type="button" className="exp-remove" onClick={() => update((next) => { next.aggregations = next.aggregations.filter((_, itemIndex) => itemIndex !== index); })}><Trash2 />{copy('Remove', '移除')}</button>
                </div>
                <FilterEditor
                  compact
                  title={copy(`Aggregation ${index + 1} filters`, `聚合 ${index + 1} 筛选`)}
                  operators={allFilterOperators}
                  items={aggregate.filters ?? []}
                  onAdd={() => update((next) => { next.aggregations[index].filters = [...(next.aggregations[index].filters ?? []), { field: '', operator: 'eq', value: '' }]; })}
                  onChange={(items) => update((next) => { next.aggregations[index].filters = items; })}
                />
              </div>;
            })}
          </section>
          <section>
            <h4>{copy('Grouping', '分组')}</h4>
            <div className="exp-grid">
              <label>{copy('Dimensions (entity.dimension, comma separated)', '维度（实体.维度，以逗号分隔）')}
                <input value={(dsl.dimensions ?? []).join(', ')} onChange={(event) => update((next) => { next.dimensions = event.target.value.split(',').map((item) => item.trim()).filter(Boolean); })} />
              </label>
              <label>{copy('Time dimension', '时间维度')}
                <input placeholder={copy('entity.date_field', '实体.时间字段')} value={dsl.time_dimension?.name ?? ''} onChange={(event) => update((next) => { const name = event.target.value.trim(); next.time_dimension = name ? { name, granularity: next.time_dimension?.granularity ?? 'day', date_range: next.time_dimension?.date_range ?? null } : null; })} />
              </label>
              {dsl.time_dimension?.name && <>
                <label>{copy('Granularity', '时间粒度')}
                  <select value={dsl.time_dimension.granularity ?? 'day'} onChange={(event) => update((next) => { if (next.time_dimension) next.time_dimension.granularity = event.target.value as TimeGranularity; })}>
                    {granularities.map((g) => <option key={g} value={g}>{g}</option>)}
                  </select>
                </label>
                <div className="grid grid-cols-2 gap-2">
                  <label>{copy('Start date', '开始日期')}
                    <input type="date" value={dsl.time_dimension.date_range?.[0] ?? ''} onChange={(event) => update((next) => { if (!next.time_dimension) return; const start = event.target.value; const end = next.time_dimension.date_range?.[1] ?? ''; next.time_dimension.date_range = start && end ? [start, end] : start ? [start, ''] : null; })} />
                  </label>
                  <label>{copy('End date', '结束日期')}
                    <input type="date" value={dsl.time_dimension.date_range?.[1] ?? ''} onChange={(event) => update((next) => { if (!next.time_dimension) return; const start = next.time_dimension.date_range?.[0] ?? ''; const end = event.target.value; next.time_dimension.date_range = start && end ? [start, end] : end ? ['', end] : null; })} />
                  </label>
                </div>
              </>}
            </div>
          </section>
          <FilterEditor title={copy('Top-level filters', '聚合前筛选')} operators={allFilterOperators} items={dsl.filters ?? []} onAdd={() => addFilter('filters')} onChange={(items) => update((next) => { next.filters = items; })} />
          <FilterEditor title={copy('HAVING (aggregation aliases)', 'HAVING（聚合别名）')} operators={havingOperators} items={dsl.having ?? []} onAdd={() => addFilter('having')} onChange={(items) => update((next) => { next.having = items; })} />
          <section>
            <h4>{copy('Query options', '查询选项')}</h4>
            <div className="exp-grid">
              <label>{copy('Join hints (JSON)', '关联提示（JSON）')}
                <input value={JSON.stringify(dsl.join_hints ?? {})} onChange={(event) => { try { const hints = JSON.parse(event.target.value) as Record<string, string>; update((next) => { next.join_hints = hints; }); } catch { /* retain previous safe value */ } }} />
              </label>
              <label>{copy('Order by (field:direction, comma separated)', '排序（字段:方向，以逗号分隔）')}
                <input value={(dsl.order_by ?? []).map((item) => `${item.field}:${item.direction}`).join(', ')} onChange={(event) => update((next) => { next.order_by = event.target.value.split(',').map((item) => item.trim()).filter(Boolean).map((item) => { const [field, direction] = item.split(':'); return { field, direction: direction === 'asc' ? 'asc' : 'desc' }; }); })} />
              </label>
              <label>{copy('Limit', '行数上限')}
                <input type="number" min="1" max="5000" value={dsl.limit ?? 500} onChange={(event) => update((next) => { next.limit = Math.max(1, Math.min(5000, Number(event.target.value) || 500)); })} />
              </label>
            </div>
          </section>
        </>}
        <footer aria-busy={isExecuting} className="flex flex-wrap justify-end gap-2.5 border-t border-[var(--sl-border)] pt-3">
          <button type="button" className="exp-secondary" data-testid="exploratory-dry-run-btn" disabled={isExecuting || !metadataAvailable} onClick={() => execute(true)}><Eye />{copy('Dry run', 'Dry Run（预览 SQL）')}</button>
          <button type="button" className="exp-primary bg-[var(--sl-accent)] text-white dark:text-[#0C1014]" data-testid="exploratory-execute-btn" disabled={isExecuting || !metadataAvailable} onClick={() => execute(false)}><Play />{isExecuting ? t('playground.dslExecutingBtn') : copy('Execute unverified query', '执行未经验证的查询')}</button>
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
  const copy = useCopy();
  return (
    <section className={compact ? 'space-y-1.5 border-t border-[var(--sl-border)] pt-2' : 'space-y-2'} aria-label={title}>
      <div className="exp-section-head">
        <h4>{title}</h4>
        <button type="button" className="exp-secondary" onClick={onAdd}><Plus />{copy('Add filter', '添加筛选')}</button>
      </div>
      {!items.length && !compact && <p className="exp-empty">{copy('No filters applied.', '未设置筛选条件。')}</p>}
      {items.map((item, index) => {
        const valueless = item.operator === 'is_null' || item.operator === 'is_not_null';
        return <div className="exp-row exp-aggregation" key={index}>
          <label>{copy('Field or alias', '字段或别名')}
            <input value={item.field} placeholder={copy('field or alias', '字段或别名')} onChange={(event) => onChange(items.map((current, currentIndex) => currentIndex === index ? { ...current, field: event.target.value } : current))} />
          </label>
          <label>{copy('Operator', '运算符')}
            <select value={item.operator} onChange={(event) => onChange(items.map((current, currentIndex) => currentIndex === index ? { ...current, operator: event.target.value as FilterConditionDSL['operator'] } : current))}>{operators.map((operator) => <option key={operator}>{operator}</option>)}</select>
          </label>
          <label>{copy('Value', '值')}
            <input disabled={valueless} value={valueless ? '' : formatFilterValue(item.value)} placeholder={valueless ? copy('N/A', '无需填值') : copy('value / JSON', '值 / JSON')} onChange={(event) => onChange(items.map((current, currentIndex) => currentIndex === index ? { ...current, value: event.target.value } : current))} />
          </label>
          <button type="button" className="exp-remove" onClick={() => onChange(items.filter((_, currentIndex) => currentIndex !== index))}><Trash2 />{copy('Remove', '移除')}</button>
        </div>;
      })}
    </section>
  );
}
