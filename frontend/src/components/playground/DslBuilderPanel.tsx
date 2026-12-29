import { json as jsonLang } from '@codemirror/lang-json';
import { EditorView } from '@codemirror/view';
import CodeMirror from '@uiw/react-codemirror';
import {
  AlertCircle,
  Code2,
  Eye,
  FormInput,
  Play,
  Plus,
  Trash2,
  X,
} from 'lucide-react';
import { useEffect, useMemo, useRef, useState } from 'react';
import type {
  FilterConditionDSL,
  FilterOperator,
  SemanticQueryDSL,
  TimeGranularity,
} from '../../lib/agentApi';
import type { DimensionDetailModel, MetricDetailModel } from '../../lib/api';
import { useI18n } from '../../lib/i18n';
import { useTheme } from '../../lib/theme';

export type DslEditorMode = 'visual' | 'json';

interface DslBuilderPanelProps {
  dsl: SemanticQueryDSL;
  onChange: (next: SemanticQueryDSL) => void;
  onExecute: (dsl: SemanticQueryDSL, dryRun: boolean) => void;
  isExecuting: boolean;
  availableMetrics?: MetricDetailModel[];
  availableDimensions?: Array<{ entity: string; dimension: DimensionDetailModel }>;
  mode?: DslEditorMode;
  onModeChange?: (mode: DslEditorMode) => void;
}

const GRANULARITY_OPTIONS: TimeGranularity[] = [
  'day',
  'week',
  'month',
  'quarter',
  'year',
  'hour',
  'raw',
  'none',
];

const FILTER_OPERATORS: FilterOperator[] = [
  'eq',
  'neq',
  'in',
  'not_in',
  'gt',
  'gte',
  'lt',
  'lte',
  'between',
  'like',
  'is_null',
  'is_not_null',
];

function formatFilterValue(value: unknown): string {
  if (value === null || value === undefined) return '';
  if (Array.isArray(value)) {
    return value.map((v) => String(v)).join(', ');
  }
  return String(value);
}

function parseFilterValue(operator: FilterOperator, raw: string): unknown {
  if (operator === 'is_null' || operator === 'is_not_null') {
    return null;
  }
  if (operator === 'in' || operator === 'not_in' || operator === 'between') {
    return raw
      .split(',')
      .map((item) => item.trim())
      .filter((item) => item.length > 0);
  }
  if (
    (operator === 'gt' || operator === 'gte' || operator === 'lt' || operator === 'lte') &&
    raw.trim() !== '' &&
    !Number.isNaN(Number(raw.trim()))
  ) {
    return Number(raw.trim());
  }
  return raw;
}

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

export function DslBuilderPanel({
  dsl,
  onChange,
  onExecute,
  isExecuting,
  availableMetrics = [],
  availableDimensions = [],
  mode: controlledMode,
  onModeChange,
}: DslBuilderPanelProps) {
  const { t } = useI18n();
  const { theme } = useTheme();

  const [internalMode, setInternalMode] = useState<DslEditorMode>('visual');
  const mode = controlledMode ?? internalMode;

  const [metricInput, setMetricInput] = useState('');
  const [dimensionInput, setDimensionInput] = useState('');

  const [jsonText, setJsonText] = useState(() => JSON.stringify(dsl, null, 2));
  const [jsonError, setJsonError] = useState<string | null>(null);
  const lastEmittedSignatureRef = useRef<string | null>(null);

  const jsonExtensions = useMemo(
    () => [
      jsonLang(),
      EditorView.lineWrapping,
      EditorView.theme({
        '&': {
          fontSize: '12px',
          fontFamily:
            '"JetBrains Mono", "SFMono-Regular", Menlo, Monaco, Consolas, monospace',
        },
      }),
    ],
    [],
  );

  // Sync incoming external DSL updates to JSON editor without clobbering active JSON typing
  useEffect(() => {
    const incomingSig = JSON.stringify(dsl);
    if (lastEmittedSignatureRef.current === incomingSig) {
      lastEmittedSignatureRef.current = null;
      return;
    }
    setJsonText(JSON.stringify(dsl, null, 2));
    setJsonError(null);
  }, [dsl]);

  function setMode(next: DslEditorMode) {
    if (onModeChange) {
      onModeChange(next);
    } else {
      setInternalMode(next);
    }
    if (next === 'json') {
      setJsonText(JSON.stringify(dsl, null, 2));
      setJsonError(null);
    }
  }

  function handleJsonChange(nextText: string) {
    setJsonText(nextText);
    try {
      const parsed: unknown = JSON.parse(nextText);
      if (!isPlainRecord(parsed) || !Array.isArray(parsed.metrics)) {
        setJsonError(t('playground.dslJsonParseError'));
        return;
      }
      setJsonError(null);
      const nextDsl: SemanticQueryDSL = {
        domain:
          typeof parsed.domain === 'string' || parsed.domain === null
            ? parsed.domain
            : null,
        metrics: parsed.metrics.map((m) => String(m)),
        dimensions: Array.isArray(parsed.dimensions)
          ? parsed.dimensions.map((d) => String(d))
          : [],
        time_dimension: isPlainRecord(parsed.time_dimension)
          ? {
              name: String(parsed.time_dimension.name ?? ''),
              granularity: (parsed.time_dimension.granularity as TimeGranularity) ?? 'day',
              date_range:
                Array.isArray(parsed.time_dimension.date_range) &&
                parsed.time_dimension.date_range.length === 2
                  ? [
                      String(parsed.time_dimension.date_range[0]),
                      String(parsed.time_dimension.date_range[1]),
                    ]
                  : null,
            }
          : null,
        filters: Array.isArray(parsed.filters)
          ? (parsed.filters as FilterConditionDSL[])
          : [],
        join_hints: isPlainRecord(parsed.join_hints)
          ? (parsed.join_hints as Record<string, string>)
          : undefined,
        unshared_dimension_mode:
          parsed.unshared_dimension_mode === 'reject' ||
          parsed.unshared_dimension_mode === 'null_pad' ||
          parsed.unshared_dimension_mode === 'broadcast'
            ? parsed.unshared_dimension_mode
            : undefined,
        order_by: Array.isArray(parsed.order_by)
          ? (parsed.order_by as SemanticQueryDSL['order_by'])
          : undefined,
        limit: typeof parsed.limit === 'number' ? parsed.limit : 500,
        dry_run: typeof parsed.dry_run === 'boolean' ? parsed.dry_run : false,
      };
      lastEmittedSignatureRef.current = JSON.stringify(nextDsl);
      onChange(nextDsl);
    } catch {
      setJsonError(t('playground.dslJsonParseError'));
    }
  }

  function addMetric(raw: string) {
    const val = raw.trim();
    if (!val || dsl.metrics.includes(val)) return;
    onChange({
      ...dsl,
      metrics: [...dsl.metrics, val],
    });
    setMetricInput('');
  }

  function removeMetric(metricName: string) {
    onChange({
      ...dsl,
      metrics: dsl.metrics.filter((m) => m !== metricName),
    });
  }

  function addDimension(raw: string) {
    const val = raw.trim();
    const current = dsl.dimensions ?? [];
    if (!val || current.includes(val)) return;
    onChange({
      ...dsl,
      dimensions: [...current, val],
    });
    setDimensionInput('');
  }

  function removeDimension(dimName: string) {
    onChange({
      ...dsl,
      dimensions: (dsl.dimensions ?? []).filter((d) => d !== dimName),
    });
  }

  function updateTimeDimension(patch: {
    name?: string;
    granularity?: TimeGranularity;
    start?: string;
    end?: string;
  }) {
    const current = dsl.time_dimension ?? {
      name: '',
      granularity: 'day' as TimeGranularity,
      date_range: null,
    };
    const nextName = patch.name !== undefined ? patch.name : current.name;
    const nextGranularity =
      patch.granularity !== undefined ? patch.granularity : current.granularity ?? 'day';
    const nextStart =
      patch.start !== undefined ? patch.start : current.date_range?.[0] ?? '';
    const nextEnd = patch.end !== undefined ? patch.end : current.date_range?.[1] ?? '';

    if (!nextName.trim() && !nextStart && !nextEnd) {
      onChange({ ...dsl, time_dimension: null });
      return;
    }

    onChange({
      ...dsl,
      time_dimension: {
        name: nextName,
        granularity: nextGranularity,
        date_range: nextStart || nextEnd ? [nextStart, nextEnd] : null,
      },
    });
  }

  function addFilter() {
    const firstDim = availableDimensions[0]
      ? `${availableDimensions[0].entity}.${availableDimensions[0].dimension.name}`
      : '';
    onChange({
      ...dsl,
      filters: [
        ...(dsl.filters ?? []),
        { field: firstDim, operator: 'eq', value: '' },
      ],
    });
  }

  function updateFilter(index: number, patch: Partial<FilterConditionDSL>) {
    const next = [...(dsl.filters ?? [])];
    const current = next[index];
    if (!current) return;
    next[index] = { ...current, ...patch };
    onChange({ ...dsl, filters: next });
  }

  function removeFilter(index: number) {
    onChange({
      ...dsl,
      filters: (dsl.filters ?? []).filter((_, idx) => idx !== index),
    });
  }

  const hasValidMetrics = dsl.metrics.some((m) => m.trim().length > 0);
  const canSubmit = hasValidMetrics && !jsonError && !isExecuting;

  const dimensionSuggestions = availableDimensions.map((item) =>
    item.dimension.name.includes('.')
      ? item.dimension.name
      : `${item.entity}.${item.dimension.name}`,
  );

  return (
    <div className="sl-card rounded-lg overflow-hidden flex flex-col">
      {/* Header + Mode Switcher */}
      <div className="px-4 py-3 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <span className="font-mono text-[11px] px-2 py-0.5 rounded bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] font-semibold">
            {t('playground.step4Tag')}
          </span>
          <h3 className="text-sm font-bold tracking-tight">
            {t('playground.step4Title')}
          </h3>
        </div>

        <div
          role="tablist"
          aria-label={t('playground.dslModeAriaLabel')}
          className="inline-flex rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] p-0.5"
        >
          <button
            type="button"
            role="tab"
            aria-selected={mode === 'visual'}
            data-testid="dsl-mode-visual"
            onClick={() => setMode('visual')}
            className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded text-xs font-medium transition-colors ${
              mode === 'visual'
                ? 'bg-[var(--sl-surface)] text-[var(--sl-accent)] shadow-xs'
                : 'text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]'
            }`}
          >
            <FormInput className="w-3.5 h-3.5" />
            <span>{t('playground.dslModeVisual')}</span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={mode === 'json'}
            data-testid="dsl-mode-json"
            onClick={() => setMode('json')}
            className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded text-xs font-medium transition-colors ${
              mode === 'json'
                ? 'bg-[var(--sl-surface)] text-[var(--sl-accent)] shadow-xs'
                : 'text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]'
            }`}
          >
            <Code2 className="w-3.5 h-3.5" />
            <span>{t('playground.dslModeJson')}</span>
          </button>
        </div>
      </div>

      {/* Editor Body */}
      <div className="p-4 space-y-4">
        {mode === 'visual' ? (
          <div className="space-y-4">
            {/* Domain & Limit */}
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
              <div className="sm:col-span-2">
                <label
                  htmlFor="dsl-domain-input"
                  className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
                >
                  {t('playground.dslDomainLabel')}
                </label>
                <input
                  id="dsl-domain-input"
                  type="text"
                  value={dsl.domain ?? ''}
                  onChange={(e) =>
                    onChange({
                      ...dsl,
                      domain: e.target.value ? e.target.value : null,
                    })
                  }
                  placeholder={t('playground.searchDomainPlaceholder')}
                  className="w-full px-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
                />
              </div>

              <div>
                <label
                  htmlFor="dsl-limit-input"
                  className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
                >
                  {t('playground.dslLimitLabel')}
                </label>
                <input
                  id="dsl-limit-input"
                  type="number"
                  min={1}
                  max={5000}
                  value={dsl.limit ?? 500}
                  onChange={(e) => {
                    const parsed = Number(e.target.value);
                    const clamped = Number.isFinite(parsed)
                      ? Math.max(1, Math.min(5000, Math.round(parsed)))
                      : 500;
                    onChange({ ...dsl, limit: clamped });
                  }}
                  className="w-full px-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
                />
              </div>
            </div>

            {/* Metrics[] */}
            <div className="space-y-1.5">
              <label
                htmlFor="dsl-metric-input"
                className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)]"
              >
                {t('playground.dslMetricsLabel')}
              </label>
              <div className="flex flex-wrap gap-1.5">
                {dsl.metrics.map((metric) => (
                  <span
                    key={metric}
                    data-testid={`dsl-metric-chip-${metric}`}
                    className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md border border-[var(--sl-accent)]/35 bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] text-xs font-mono font-medium"
                  >
                    <span>{metric}</span>
                    <button
                      type="button"
                      aria-label={t('playground.dslRemoveMetricAria').replace('{metric}', metric)}
                      onClick={() => removeMetric(metric)}
                      className="hover:text-[var(--sl-crimson)]"
                    >
                      <X className="w-3 h-3" />
                    </button>
                  </span>
                ))}
              </div>
              <div className="flex flex-wrap gap-2">
                {availableMetrics.length > 0 && (
                  <select
                    aria-label={t('playground.dslSelectMetricAria')}
                    value=""
                    onChange={(e) => {
                      if (e.target.value) addMetric(e.target.value);
                    }}
                    className="px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
                  >
                    <option value="">+ {t('playground.dslMetricsPlaceholder')}</option>
                    {availableMetrics.map((m) => (
                      <option key={`${m.domain}.${m.name}`} value={m.name}>
                        {m.name} ({m.type})
                      </option>
                    ))}
                  </select>
                )}
                <div className="flex-1 min-w-[180px] flex gap-1.5">
                  <input
                    id="dsl-metric-input"
                    type="text"
                    value={metricInput}
                    onChange={(e) => setMetricInput(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') {
                        e.preventDefault();
                        addMetric(metricInput);
                      }
                    }}
                    placeholder={t('playground.dslMetricsPlaceholder')}
                    className="flex-1 px-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
                  />
                  <button
                    type="button"
                    onClick={() => addMetric(metricInput)}
                    className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] text-xs font-medium"
                  >
                    <Plus className="w-3.5 h-3.5" />
                    <span>{t('playground.dslAddItem')}</span>
                  </button>
                </div>
              </div>
            </div>

            {/* Dimensions[] */}
            <div className="space-y-1.5">
              <label
                htmlFor="dsl-dimension-input"
                className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)]"
              >
                {t('playground.dslDimensionsLabel')}
              </label>
              <div className="flex flex-wrap gap-1.5">
                {(dsl.dimensions ?? []).map((dim) => (
                  <span
                    key={dim}
                    data-testid={`dsl-dimension-chip-${dim}`}
                    className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-[var(--sl-ink)] text-xs font-mono"
                  >
                    <span>{dim}</span>
                    <button
                      type="button"
                      aria-label={t('playground.dslRemoveDimAria').replace('{dim}', dim)}
                      onClick={() => removeDimension(dim)}
                      className="text-[var(--sl-ink-muted)] hover:text-[var(--sl-crimson)]"
                    >
                      <X className="w-3 h-3" />
                    </button>
                  </span>
                ))}
              </div>
              <div className="flex flex-wrap gap-2">
                {dimensionSuggestions.length > 0 && (
                  <select
                    aria-label={t('playground.dslSelectDimAria')}
                    value=""
                    onChange={(e) => {
                      if (e.target.value) addDimension(e.target.value);
                    }}
                    className="px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
                  >
                    <option value="">+ {t('playground.dslDimensionsPlaceholder')}</option>
                    {dimensionSuggestions.map((dimRef) => (
                      <option key={dimRef} value={dimRef}>
                        {dimRef}
                      </option>
                    ))}
                  </select>
                )}
                <div className="flex-1 min-w-[180px] flex gap-1.5">
                  <input
                    id="dsl-dimension-input"
                    type="text"
                    value={dimensionInput}
                    onChange={(e) => setDimensionInput(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') {
                        e.preventDefault();
                        addDimension(dimensionInput);
                      }
                    }}
                    placeholder={t('playground.dslDimensionsPlaceholder')}
                    className="flex-1 px-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
                  />
                  <button
                    type="button"
                    onClick={() => addDimension(dimensionInput)}
                    className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] text-xs font-medium"
                  >
                    <Plus className="w-3.5 h-3.5" />
                    <span>{t('playground.dslAddItem')}</span>
                  </button>
                </div>
              </div>
            </div>

            {/* Time Dimension */}
            <div className="rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] p-3 space-y-2.5">
              <div className="text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)]">
                {t('playground.dslTimeDimensionLabel')}
              </div>
              <div className="grid grid-cols-1 sm:grid-cols-4 gap-2.5">
                <input
                  type="text"
                  aria-label={t('playground.dslTimeDimensionLabel')}
                  value={dsl.time_dimension?.name ?? ''}
                  onChange={(e) => updateTimeDimension({ name: e.target.value })}
                  placeholder={t('playground.dslTimeDimNamePlaceholder')}
                  className="sm:col-span-2 px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs font-mono text-[var(--sl-ink)]"
                />
                <select
                  aria-label={t('playground.dslGranularityLabel')}
                  value={dsl.time_dimension?.granularity ?? 'day'}
                  onChange={(e) =>
                    updateTimeDimension({
                      granularity: e.target.value as TimeGranularity,
                    })
                  }
                  className="px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs font-mono text-[var(--sl-ink)]"
                >
                  {GRANULARITY_OPTIONS.map((g) => (
                    <option key={g} value={g}>
                      {g}
                    </option>
                  ))}
                </select>
                <div className="grid grid-cols-2 gap-1.5 sm:col-span-4 md:col-span-1">
                  <input
                    type="text"
                    aria-label={t('playground.dslDateStartLabel')}
                    value={dsl.time_dimension?.date_range?.[0] ?? ''}
                    onChange={(e) => updateTimeDimension({ start: e.target.value })}
                    placeholder="2026-01-01"
                    className="px-2 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs font-mono text-[var(--sl-ink)]"
                  />
                  <input
                    type="text"
                    aria-label={t('playground.dslDateEndLabel')}
                    value={dsl.time_dimension?.date_range?.[1] ?? ''}
                    onChange={(e) => updateTimeDimension({ end: e.target.value })}
                    placeholder="2026-01-31"
                    className="px-2 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs font-mono text-[var(--sl-ink)]"
                  />
                </div>
              </div>
            </div>

            {/* Filters[] */}
            <div className="space-y-2">
              <div className="flex items-center justify-between">
                <span className="text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)]">
                  {t('playground.dslFiltersLabel')}
                </span>
                <button
                  type="button"
                  data-testid="dsl-add-filter-btn"
                  onClick={addFilter}
                  className="inline-flex items-center gap-1 px-2.5 py-1 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] text-xs font-medium"
                >
                  <Plus className="w-3 h-3" />
                  <span>{t('playground.dslAddFilter')}</span>
                </button>
              </div>

              {(dsl.filters ?? []).length > 0 && (
                <div className="space-y-2">
                  {(dsl.filters ?? []).map((flt, idx) => {
                    const valueDisabled =
                      flt.operator === 'is_null' || flt.operator === 'is_not_null';
                    return (
                      <div
                        key={`${idx}-${flt.field}`}
                        data-testid={`dsl-filter-row-${idx}`}
                        className="grid grid-cols-1 sm:grid-cols-12 gap-2 items-center rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] p-2"
                      >
                        <input
                          type="text"
                          aria-label={t('playground.dslFilterFieldAria').replace('{index}', String(idx + 1))}
                          value={flt.field}
                          onChange={(e) =>
                            updateFilter(idx, { field: e.target.value })
                          }
                          placeholder={t('playground.dslFilterFieldPlaceholder')}
                          className="sm:col-span-4 px-2.5 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs font-mono text-[var(--sl-ink)]"
                        />
                        <select
                          aria-label={t('playground.dslFilterOperatorAria').replace('{index}', String(idx + 1))}
                          value={flt.operator}
                          onChange={(e) =>
                            updateFilter(idx, {
                              operator: e.target.value as FilterOperator,
                            })
                          }
                          className="sm:col-span-3 px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs font-mono text-[var(--sl-ink)]"
                        >
                          {FILTER_OPERATORS.map((op) => (
                            <option key={op} value={op}>
                              {op}
                            </option>
                          ))}
                        </select>
                        <input
                          type="text"
                          aria-label={t('playground.dslFilterValueAria').replace('{index}', String(idx + 1))}
                          disabled={valueDisabled}
                          value={valueDisabled ? '' : formatFilterValue(flt.value)}
                          onChange={(e) =>
                            updateFilter(idx, {
                              value: parseFilterValue(flt.operator, e.target.value),
                            })
                          }
                          placeholder={t('playground.dslFilterValuePlaceholder')}
                          className="sm:col-span-4 px-2.5 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] text-xs font-mono text-[var(--sl-ink)] disabled:opacity-50"
                        />
                        <button
                          type="button"
                          aria-label={t('playground.dslRemoveFilterAria').replace('{index}', String(idx + 1))}
                          onClick={() => removeFilter(idx)}
                          className="sm:col-span-1 inline-flex items-center justify-center p-1.5 rounded text-[var(--sl-ink-muted)] hover:text-[var(--sl-crimson)]"
                        >
                          <Trash2 className="w-3.5 h-3.5" />
                        </button>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            {/* Dry Run Checkbox */}
            <label className="inline-flex items-center gap-2 text-xs text-[var(--sl-ink-muted)] cursor-pointer select-none">
              <input
                type="checkbox"
                checked={Boolean(dsl.dry_run)}
                onChange={(e) => onChange({ ...dsl, dry_run: e.target.checked })}
                className="rounded border-[var(--sl-border-strong)] accent-[var(--sl-accent)]"
              />
              <span>{t('playground.dslDryRunLabel')}</span>
            </label>
          </div>
        ) : (
          <div className="space-y-2" data-testid="dsl-json-editor-wrap">
            <div className="rounded-md overflow-hidden border border-[var(--sl-border-strong)]">
              <CodeMirror
                value={jsonText}
                height="280px"
                theme={theme === 'dark' ? 'dark' : 'light'}
                extensions={jsonExtensions}
                onChange={handleJsonChange}
                basicSetup={{
                  lineNumbers: true,
                  foldGutter: true,
                  bracketMatching: true,
                  autocompletion: false,
                }}
              />
            </div>
            {jsonError && (
              <div
                role="alert"
                className="flex items-center gap-2 px-3 py-2 rounded-md border border-[var(--sl-crimson)]/35 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] text-xs font-mono"
              >
                <AlertCircle className="w-4 h-4 shrink-0" />
                <span>{jsonError}</span>
              </div>
            )}
          </div>
        )}

        {!hasValidMetrics && !jsonError && (
          <div className="text-xs font-mono text-[var(--sl-amber)]">
            {t('playground.dslMetricsRequiredHint')}
          </div>
        )}

        {/* Action Footer */}
        <div className="pt-2 border-t border-[var(--sl-border)] flex flex-wrap items-center justify-end gap-2.5">
          <button
            type="button"
            data-testid="dsl-dry-run-btn"
            disabled={!canSubmit}
            onClick={() => onExecute({ ...dsl, dry_run: true }, true)}
            className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] text-xs font-semibold text-[var(--sl-ink)] transition-colors disabled:opacity-50"
          >
            <Eye className="w-3.5 h-3.5 text-[var(--sl-accent)]" />
            <span>{t('playground.dslDryRunBtn')}</span>
          </button>
          <button
            type="button"
            data-testid="dsl-execute-btn"
            disabled={!canSubmit}
            onClick={() => onExecute({ ...dsl, dry_run: false }, false)}
            className="inline-flex items-center gap-1.5 px-4 py-2 rounded-md bg-[var(--sl-accent)] hover:bg-[var(--sl-accent-hover)] text-white dark:text-[#0C1014] text-xs font-semibold transition-colors disabled:opacity-50"
          >
            <Play className="w-3.5 h-3.5" />
            <span>
              {isExecuting ? t('playground.dslExecutingBtn') : t('playground.dslExecuteBtn')}
            </span>
          </button>
        </div>
      </div>
    </div>
  );
}
