import { useEffect, useMemo, useState } from 'react';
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
const operators: FilterConditionDSL['operator'][] = ['eq', 'neq', 'gt', 'gte', 'lt', 'lte', 'between'];

function cloneDsl(dsl: ExploratoryQueryDSL): ExploratoryQueryDSL {
  return JSON.parse(JSON.stringify(dsl)) as ExploratoryQueryDSL;
}

function compatibleFunctions(metadata: ExploratoryMetadataModel | null | undefined, domain: string, root: string, field: string | null): ExploratoryAggregationFunction[] {
  if (!field) return ['count_rows'];
  const entity = metadata?.domains.find((item) => item.domain === domain)?.entities.find((item) => item.name === root);
  const capability = [...(entity?.dimensions ?? []), ...(entity?.measures ?? [])].find((item) => item.name === field);
  const allowed = new Set<ExploratoryAggregationFunction>(['count_non_null', 'count_distinct', 'sum', 'avg', 'min', 'max']);
  return (capability?.functions ?? []).filter((item): item is ExploratoryAggregationFunction => allowed.has(item as ExploratoryAggregationFunction));
}

export function ExploratoryDslBuilderPanel({ dsl, onChange, onExecute, isExecuting, metadata }: Props) {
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
      if (!parsed.domain || !parsed.root_entity || !parsed.purpose || !Array.isArray(parsed.aggregations) || parsed.aggregations.length === 0) throw new Error('A domain, root entity, purpose, and aggregation are required.');
      setJsonError(null); onChange(parsed); return parsed;
    } catch (error) { setJsonError(error instanceof Error ? error.message : 'Invalid JSON.'); return null; }
  };
  const execute = (dryRun: boolean) => {
    if (!metadataAvailable) return;
    const candidate = mode === 'json' ? parseRaw() : dsl;
    if (candidate) onExecute({ ...candidate, dry_run: dryRun }, dryRun);
  };
  const addFilter = (key: 'filters' | 'having') => update((next) => { next[key] = [...(next[key] ?? []), { field: '', operator: 'eq', value: '' }]; });

  return <section className="sl-card rounded-lg overflow-hidden" data-testid="exploratory-builder-panel">
    <div className="px-4 py-3 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex justify-between gap-2"><div><b>Exploratory Aggregation</b><p className="text-xs text-[var(--sl-ink-muted)]">Ad hoc calculations are always unverified.</p></div><div className="flex gap-1"><button type="button" data-testid="exploratory-mode-visual" onClick={() => setMode('visual')}>Visual</button><button type="button" data-testid="exploratory-mode-json" onClick={() => setMode('json')}>Raw JSON</button></div></div>
    {!metadata?.domains.length ? <div data-testid="exploratory-metadata-unavailable" className="m-4 rounded border p-3 text-xs">Exploration is unavailable because authorized discovery metadata was not returned.</div> : null}
    <div className="p-4 space-y-4">
      {mode === 'json' ? <><textarea aria-label="Exploratory query JSON" data-testid="exploratory-json-input" value={raw} onChange={(event) => { setRaw(event.target.value); setJsonError(null); }} className="w-full min-h-72 font-mono text-xs border rounded p-2" />{jsonError && <p data-testid="exploratory-json-error" role="alert" className="text-xs text-[var(--sl-crimson)]">{jsonError}</p>}</> : <>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3"><label>Domain<select value={dsl.domain} onChange={(event) => update((next) => { next.domain = event.target.value; next.root_entity = metadata?.domains.find((item) => item.domain === event.target.value)?.entities[0]?.name ?? ''; })}><option value="">Select domain</option>{metadata?.domains.map((item) => <option key={item.domain} value={item.domain}>{item.domain}</option>)}</select></label><label>Root entity<select data-testid="exploratory-root-entity" value={dsl.root_entity} onChange={(event) => update((next) => { next.root_entity = event.target.value; })}><option value="">Select root</option>{roots.map((item) => <option key={item.name} value={item.name}>{item.name}</option>)}</select></label></div>
        <label>User question<input aria-label="User question" value={dsl.purpose.user_question} onChange={(event) => update((next) => { next.purpose.user_question = event.target.value; })} /></label><label>Reason<input aria-label="Reason" value={dsl.purpose.reason} onChange={(event) => update((next) => { next.purpose.reason = event.target.value; })} /></label><label>Considered governed metrics (comma separated)<input value={dsl.purpose.considered_metrics.join(', ')} onChange={(event) => update((next) => { next.purpose.considered_metrics = event.target.value.split(',').map((item) => item.trim()).filter(Boolean); })} /></label>
        <div className="space-y-2"><b className="text-sm">Aggregations</b>{dsl.aggregations.map((aggregate, index) => { const allowed = compatibleFunctions(metadata, dsl.domain, dsl.root_entity, aggregate.field); return <div key={index} data-testid={`exploratory-aggregate-${index}`} className="grid grid-cols-4 gap-2"><select value={aggregate.field ?? ''} onChange={(event) => update((next) => { next.aggregations[index].field = event.target.value || null; next.aggregations[index].function = event.target.value ? (compatibleFunctions(metadata, next.domain, next.root_entity, event.target.value)[0] as ExploratoryAggregationFunction ?? 'count_non_null') : 'count_rows'; })}><option value="">count rows</option>{fieldOptions.map((field) => <option key={field.name} value={field.name}>{field.name}</option>)}</select><select value={aggregate.function} onChange={(event) => update((next) => { next.aggregations[index].function = event.target.value as ExploratoryAggregationFunction; })}>{(aggregate.field ? allowed : ['count_rows']).map((item) => <option key={item}>{item}</option>)}</select><input aria-label={`Aggregation ${index + 1} alias`} value={aggregate.alias} onChange={(event) => update((next) => { next.aggregations[index].alias = event.target.value; })} /><button type="button" onClick={() => update((next) => { next.aggregations = next.aggregations.filter((_, itemIndex) => itemIndex !== index); })}>Remove</button></div>; })}<button type="button" onClick={() => update((next) => { next.aggregations.push({ function: 'count_rows', field: null, alias: `aggregate_${next.aggregations.length + 1}`, filters: [] }); })}>Add aggregation</button></div>
        <label>Dimensions (comma separated, from discovery)<input value={(dsl.dimensions ?? []).join(', ')} onChange={(event) => update((next) => { const allowed = new Set(root?.dimensions.map((item) => item.name) ?? []); next.dimensions = event.target.value.split(',').map((item) => item.trim()).filter((item) => allowed.has(item)); })} /></label><label>Time dimension<input placeholder="Discovery field name" value={dsl.time_dimension?.name ?? ''} onChange={(event) => update((next) => { const name = event.target.value; next.time_dimension = name ? { name, granularity: 'day' as TimeGranularity, date_range: null } : null; })} /></label>
        <FilterEditor title="Top-level filters" items={dsl.filters ?? []} onAdd={() => addFilter('filters')} onChange={(items) => update((next) => { next.filters = items; })} /><FilterEditor title="HAVING (aggregation aliases)" items={dsl.having ?? []} onAdd={() => addFilter('having')} onChange={(items) => update((next) => { next.having = items; })} /><label>Join hints (JSON)<input value={JSON.stringify(dsl.join_hints ?? {})} onChange={(event) => { try { const hints = JSON.parse(event.target.value) as Record<string, string>; update((next) => { next.join_hints = hints; }); } catch { /* retain previous safe value */ } }} /></label><label>Order by (field:direction, comma separated)<input value={(dsl.order_by ?? []).map((item) => `${item.field}:${item.direction}`).join(', ')} onChange={(event) => update((next) => { next.order_by = event.target.value.split(',').map((item) => item.trim()).filter(Boolean).map((item) => { const [field, direction] = item.split(':'); return { field, direction: direction === 'asc' ? 'asc' : 'desc' }; }); })} /></label><label>Limit<input type="number" min="1" max="5000" value={dsl.limit ?? 500} onChange={(event) => update((next) => { next.limit = Math.max(1, Math.min(5000, Number(event.target.value) || 500)); })} /></label>
      </>}
      <div className="flex gap-2"><button type="button" data-testid="exploratory-execute-btn" disabled={isExecuting || !metadataAvailable} onClick={() => execute(false)}>Execute unverified query</button><button type="button" data-testid="exploratory-dry-run-btn" disabled={isExecuting || !metadataAvailable} onClick={() => execute(true)}>Dry run</button></div>
    </div>
  </section>;
}

function FilterEditor({ title, items, onAdd, onChange }: { title: string; items: FilterConditionDSL[]; onAdd: () => void; onChange: (items: FilterConditionDSL[]) => void }) {
  return <div><b className="text-sm">{title}</b>{items.map((item, index) => <div key={index} className="grid grid-cols-3 gap-2"><input value={item.field} placeholder="field or alias" onChange={(event) => onChange(items.map((current, currentIndex) => currentIndex === index ? { ...current, field: event.target.value } : current))} /><select value={item.operator} onChange={(event) => onChange(items.map((current, currentIndex) => currentIndex === index ? { ...current, operator: event.target.value as FilterConditionDSL['operator'] } : current))}>{operators.map((operator) => <option key={operator}>{operator}</option>)}</select><input value={String(item.value ?? '')} placeholder="value" onChange={(event) => onChange(items.map((current, currentIndex) => currentIndex === index ? { ...current, value: event.target.value } : current))} /></div>)}<button type="button" onClick={onAdd}>Add filter</button></div>;
}
