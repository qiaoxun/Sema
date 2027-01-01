import {
  AlertCircle,
  AlertTriangle,
  ArrowRight,
  BookOpen,
  Box,
  CheckCircle2,
  Clock,
  Filter,
  GitFork,
  Hash,
  Layers,
  Plus,
  Search,
  Sparkles,
  Tag,
} from 'lucide-react';
import { useMemo, useState, type FormEvent } from 'react';
import {
  DslBuilderPanel,
  type DslEditorMode,
} from '../components/playground/DslBuilderPanel';
import { QueryResultPanel } from '../components/playground/QueryResultPanel';
import { ExploratoryDslBuilderPanel } from '../components/playground/ExploratoryDslBuilderPanel';
import { AgentAskPanel } from '../components/playground/AgentAskPanel';
import {
  useExecuteExploratoryQueryMutation,
  useExecuteSemanticQueryMutation,
  useGetModelDetailsMutation,
  useLookupDimensionValuesMutation,
  useSearchSemanticAssetsMutation,
  type ExploratoryQueryDSL,
  type SemanticQueryDSL,
  type TimeGranularity,
} from '../lib/agentApi';
import {
  ApiError,
  type DimensionDetailModel,
  type EnumMatchItem,
  type SearchEntityHit,
  type SearchGlossaryHit,
  type SearchMetricHit,
  type SearchVerifiedQueryHit,
} from '../lib/api';
import { useAuth } from '../lib/auth';
import { useI18n } from '../lib/i18n';

interface OptionalRrfScores {
  rrf_score?: number;
  vec_rank?: number | null;
  bm25_rank?: number | null;
  trgm_score?: number | null;
}

function parseCommaList(raw: string): string[] {
  return Array.from(
    new Set(
      raw
        .split(',')
        .map((item) => item.trim())
        .filter(Boolean),
    ),
  );
}

function qualifyDimensionRef(entity: string, dimension: string): string {
  const cleanDim = dimension.trim();
  const cleanEntity = entity.trim();
  if (!cleanEntity || cleanDim.includes('.')) {
    return cleanDim;
  }
  return `${cleanEntity}.${cleanDim}`;
}

function renderErrorMessage(err: unknown): string {
  if (err instanceof ApiError) {
    return `${err.errorCode}: ${err.message}`;
  }
  if (err instanceof Error) {
    return err.message;
  }
  return 'Request failed';
}

function HitScorePills({ hit }: { hit: { score: number } & OptionalRrfScores }) {
  const { t } = useI18n();
  const rrf = typeof hit.rrf_score === 'number' ? hit.rrf_score : hit.score;

  return (
    <div className="flex flex-wrap items-center gap-1 font-mono text-[10px]">
      <span className="px-1.5 py-0.5 rounded bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] font-semibold tabular-nums">
        {t('playground.scoreRrf')}: {rrf.toFixed(4)}
      </span>
      {typeof hit.vec_rank === 'number' && (
        <span className="px-1.5 py-0.5 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)] text-[var(--sl-ink-muted)] tabular-nums">
          {t('playground.scoreVecRank')}
          {hit.vec_rank}
        </span>
      )}
      {typeof hit.bm25_rank === 'number' && (
        <span className="px-1.5 py-0.5 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)] text-[var(--sl-ink-muted)] tabular-nums">
          {t('playground.scoreBm25Rank')}
          {hit.bm25_rank}
        </span>
      )}
      {typeof hit.trgm_score === 'number' && (
        <span className="px-1.5 py-0.5 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)] text-[var(--sl-ink-muted)] tabular-nums">
          {t('playground.scoreTrgm')}: {hit.trgm_score.toFixed(2)}
        </span>
      )}
    </div>
  );
}

function sourceBadgeClass(source: EnumMatchItem['source']): string {
  switch (source) {
    case 'dictionary':
      return 'bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)] border-[var(--sl-emerald)]/30';
    case 'sample_cache':
      return 'bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] border-[var(--sl-accent)]/30';
    case 'live':
      return 'bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] border-[var(--sl-amber)]/30';
  }
}

export function PlaygroundPage() {
  const { caller } = useAuth();
  const { t } = useI18n();

  // Step 1 state
  const [searchQueryText, setSearchQueryText] = useState('');
  const [searchDomain, setSearchDomain] = useState('');
  const [searchTopK, setSearchTopK] = useState(5);

  // Step 2 state
  const [detailsDomain, setDetailsDomain] = useState('');
  const [entityNamesInput, setEntityNamesInput] = useState('');
  const [metricNamesInput, setMetricNamesInput] = useState('');

  // Step 3 state
  const [lookupDomain, setLookupDomain] = useState('');
  const [lookupEntity, setLookupEntity] = useState('');
  const [lookupDimension, setLookupDimension] = useState('');
  const [lookupKeyword, setLookupKeyword] = useState('');
  const [lookupLimit, setLookupLimit] = useState(10);

  // Step 4 state
  const [dsl, setDsl] = useState<SemanticQueryDSL>({
    domain: null,
    metrics: [],
    dimensions: [],
    time_dimension: null,
    filters: [],
    limit: 500,
    dry_run: false,
  });
  const [dslEditorMode, setDslEditorMode] = useState<DslEditorMode>('visual');
  const [queryMode, setQueryMode] = useState<'governed' | 'exploratory' | 'ask'>('governed');
  const [exploratoryDsl, setExploratoryDsl] = useState<ExploratoryQueryDSL>({
    domain: '', root_entity: '',
    purpose: { user_question: '', reason: '', considered_metrics: [] },
    aggregations: [{ function: 'count_rows', field: null, alias: 'row_count', filters: [] }],
    dimensions: [], filters: [], having: [], join_hints: {}, order_by: [], limit: 500, dry_run: false,
  });

  const searchMutation = useSearchSemanticAssetsMutation();
  const detailsMutation = useGetModelDetailsMutation();
  const lookupMutation = useLookupDimensionValuesMutation();
  const executeMutation = useExecuteSemanticQueryMutation();
  const executeExploratoryMutation = useExecuteExploratoryQueryMutation();

  const availableMetrics = detailsMutation.data?.metrics ?? [];
  const availableDimensions = useMemo(() => {
    const list: Array<{ entity: string; dimension: DimensionDetailModel }> = [];
    for (const ent of detailsMutation.data?.entities ?? []) {
      for (const dim of ent.dimensions) {
        list.push({ entity: ent.name, dimension: dim });
      }
    }
    return list;
  }, [detailsMutation.data]);

  function handleSearchSubmit(e: FormEvent) {
    e.preventDefault();
    if (!searchQueryText.trim()) return;
    searchMutation.mutate({
      query: searchQueryText.trim(),
      domain: searchDomain.trim() || null,
      top_k: Math.max(1, Math.min(20, searchTopK)),
    });
  }

  function triggerGetDetails(params: {
    domain?: string | null;
    entityNames?: string[];
    metricNames?: string[];
  }) {
    const nextEntities = params.entityNames ?? parseCommaList(entityNamesInput);
    const nextMetrics = params.metricNames ?? parseCommaList(metricNamesInput);
    const nextDomain =
      params.domain !== undefined ? params.domain ?? '' : detailsDomain;

    setDetailsDomain(nextDomain);
    setEntityNamesInput(nextEntities.join(', '));
    setMetricNamesInput(nextMetrics.join(', '));

    detailsMutation.mutate({
      domain: nextDomain.trim() || null,
      entity_names: nextEntities.length > 0 ? nextEntities : null,
      metric_names: nextMetrics.length > 0 ? nextMetrics : null,
    });
  }

  function handleEntityHitClick(hit: SearchEntityHit) {
    const mergedEntities = Array.from(
      new Set([...parseCommaList(entityNamesInput), hit.name]),
    );
    setDsl((prev) => ({
      ...prev,
      domain: prev.domain || hit.domain,
    }));
    triggerGetDetails({
      domain: hit.domain,
      entityNames: mergedEntities,
    });
  }

  function handleMetricHitClick(hit: SearchMetricHit) {
    const mergedMetrics = Array.from(
      new Set([...parseCommaList(metricNamesInput), hit.name]),
    );
    const mergedEntities = hit.entity
      ? Array.from(new Set([...parseCommaList(entityNamesInput), hit.entity]))
      : parseCommaList(entityNamesInput);

    setDsl((prev) => ({
      ...prev,
      domain: prev.domain || hit.domain,
      metrics: prev.metrics.includes(hit.name)
        ? prev.metrics
        : [...prev.metrics, hit.name],
    }));

    triggerGetDetails({
      domain: hit.domain,
      entityNames: mergedEntities,
      metricNames: mergedMetrics,
    });
  }

  function handleGlossaryHitClick(hit: SearchGlossaryHit) {
    const mergedMetrics = Array.from(
      new Set([...parseCommaList(metricNamesInput), ...hit.mapped_metrics]),
    );
    setDsl((prev) => ({
      ...prev,
      domain: prev.domain || hit.domain,
    }));
    triggerGetDetails({
      domain: hit.domain,
      metricNames: mergedMetrics,
    });
  }

  function handleVerifiedQueryClick(hit: SearchVerifiedQueryHit) {
    const rawDsl = hit.dsl ?? {};
    const rawMetrics = Array.isArray(rawDsl.metrics)
      ? rawDsl.metrics.map((m) => String(m))
      : hit.metrics;
    const rawDimensions = Array.isArray(rawDsl.dimensions)
      ? rawDsl.dimensions.map((d) => String(d))
      : hit.dimensions;

    const nextDsl: SemanticQueryDSL = {
      domain:
        typeof rawDsl.domain === 'string' ? rawDsl.domain : hit.domain,
      metrics: rawMetrics,
      dimensions: rawDimensions,
      time_dimension:
        rawDsl.time_dimension &&
        typeof rawDsl.time_dimension === 'object' &&
        !Array.isArray(rawDsl.time_dimension)
          ? {
              name: String((rawDsl.time_dimension as Record<string, unknown>).name ?? ''),
              granularity:
                ((rawDsl.time_dimension as Record<string, unknown>)
                  .granularity as TimeGranularity) ?? 'day',
              date_range: Array.isArray(
                (rawDsl.time_dimension as Record<string, unknown>).date_range,
              )
                ? [
                    String(
                      (
                        (rawDsl.time_dimension as Record<string, unknown>)
                          .date_range as unknown[]
                      )[0] ?? '',
                    ),
                    String(
                      (
                        (rawDsl.time_dimension as Record<string, unknown>)
                          .date_range as unknown[]
                      )[1] ?? '',
                    ),
                  ]
                : null,
            }
          : null,
      filters: Array.isArray(rawDsl.filters)
        ? (rawDsl.filters as SemanticQueryDSL['filters'])
        : [],
      limit: typeof rawDsl.limit === 'number' ? rawDsl.limit : 500,
      dry_run: Boolean(rawDsl.dry_run),
    };
    setDsl(nextDsl);

    triggerGetDetails({
      domain: hit.domain,
      metricNames: rawMetrics,
    });
  }

  function handleDetailsFormSubmit(e: FormEvent) {
    e.preventDefault();
    triggerGetDetails({});
  }

  function handleLookupFromDimension(
    domain: string,
    entityName: string,
    dimensionName: string,
  ) {
    setLookupDomain(domain);
    setLookupEntity(entityName);
    setLookupDimension(dimensionName);
    lookupMutation.mutate({
      domain: domain || null,
      entity: entityName,
      dimension: dimensionName,
      keyword: lookupKeyword,
      limit: lookupLimit,
    });
  }

  function handleLookupSubmit(e: FormEvent) {
    e.preventDefault();
    if (!lookupEntity.trim() || !lookupDimension.trim()) return;
    lookupMutation.mutate({
      domain: lookupDomain.trim() || null,
      entity: lookupEntity.trim(),
      dimension: lookupDimension.trim(),
      keyword: lookupKeyword.trim(),
      limit: Math.max(1, Math.min(100, lookupLimit)),
    });
  }

  function handleUseMatchAsFilter(
    entity: string,
    dimension: string,
    value: string,
  ) {
    const fieldRef = qualifyDimensionRef(entity, dimension);
    setDsl((prev) => {
      const existing = prev.filters ?? [];
      const alreadyExists = existing.some(
        (f) => f.field === fieldRef && f.operator === 'eq' && f.value === value,
      );
      if (alreadyExists) return prev;
      return {
        ...prev,
        domain: prev.domain || lookupDomain || detailsDomain || null,
        filters: [...existing, { field: fieldRef, operator: 'eq', value }],
      };
    });
  }

  function handleAddMetricToDsl(domain: string, metricName: string) {
    setDsl((prev) => ({
      ...prev,
      domain: prev.domain || domain,
      metrics: prev.metrics.includes(metricName)
        ? prev.metrics
        : [...prev.metrics, metricName],
    }));
  }

  function handleAddDimensionToDsl(
    domain: string,
    entityName: string,
    dimName: string,
  ) {
    const ref = qualifyDimensionRef(entityName, dimName);
    setDsl((prev) => ({
      ...prev,
      domain: prev.domain || domain,
      dimensions: (prev.dimensions ?? []).includes(ref)
        ? prev.dimensions
        : [...(prev.dimensions ?? []), ref],
    }));
  }

  function handleSetTimeDimension(
    domain: string,
    entityName: string,
    dimName: string,
  ) {
    const ref = qualifyDimensionRef(entityName, dimName);
    setDsl((prev) => ({
      ...prev,
      domain: prev.domain || domain,
      time_dimension: {
        name: ref,
        granularity: prev.time_dimension?.granularity ?? 'day',
        date_range: prev.time_dimension?.date_range ?? null,
      },
    }));
  }

  function handleExecuteDsl(nextDsl: SemanticQueryDSL, dryRun: boolean) {
    const updated: SemanticQueryDSL = { ...nextDsl, dry_run: dryRun };
    setDsl(updated);
    executeMutation.mutate(updated);
  }

  function handleExecuteExploratoryDsl(nextDsl: ExploratoryQueryDSL, dryRun: boolean) {
    const updated = { ...nextDsl, dry_run: dryRun };
    setExploratoryDsl(updated);
    executeExploratoryMutation.mutate(updated);
  }

  const searchResults = searchMutation.data;
  const lookupResults = lookupMutation.data;
  const totalHits = searchResults
    ? searchResults.entities.length +
      searchResults.metrics.length +
      searchResults.glossary.length +
      searchResults.verified_queries.length
    : 0;

  return (
    <div className="space-y-6">
      {/* Page Header */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
        <div>
          <h2 className="text-xl font-bold tracking-tight">
            {t('playground.title')}
          </h2>
          <p className="mt-1 text-sm text-[var(--sl-ink-muted)]">
            {t('playground.subtitle')}
          </p>
        </div>
      </div>

      {/* 4-Step Pipeline Grid */}
      <div className="grid grid-cols-1 xl:grid-cols-12 gap-5 items-start">
        {/* Left Column: Steps 1, 2, 3 */}
        <div className="xl:col-span-5 space-y-5">
          {/* STEP 1: search_semantic_assets */}
          <section className="sl-card rounded-lg overflow-hidden" data-testid="step-1-search">
            <div className="px-4 py-3 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex items-center justify-between gap-2">
              <div className="flex items-center gap-2 min-w-0">
                <span className="font-mono text-[11px] px-2 py-0.5 rounded bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] font-semibold shrink-0">
                  {t('playground.step1Tag')}
                </span>
              </div>
              {searchResults && (
                <span
                  className={`font-mono text-[10px] font-semibold px-2 py-0.5 rounded ${
                    searchResults.search_mode === 'hybrid'
                      ? 'bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)]'
                      : 'bg-[var(--sl-amber-soft)] text-[var(--sl-amber)]'
                  }`}
                >
                  {searchResults.search_mode === 'hybrid'
                    ? t('playground.searchModeHybrid')
                    : t('playground.searchModeFallback')}
                </span>
              )}
            </div>

            <div className="p-4 space-y-3">
              <form onSubmit={handleSearchSubmit} className="space-y-2.5">
                <div>
                  <label
                    htmlFor="search-query-input"
                    className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
                  >
                    {t('playground.searchQueryLabel')}
                  </label>
                  <div className="relative">
                    <Search className="w-3.5 h-3.5 text-[var(--sl-ink-subtle)] absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none" />
                    <input
                      id="search-query-input"
                      data-testid="search-query-input"
                      type="text"
                      value={searchQueryText}
                      onChange={(e) => setSearchQueryText(e.target.value)}
                      placeholder={t('playground.searchQueryPlaceholder')}
                      className="w-full pl-8 pr-3 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs text-[var(--sl-ink)] focus:outline-none focus:ring-2 focus:ring-[var(--sl-accent)]/30 focus:border-[var(--sl-accent)]"
                    />
                  </div>
                </div>

                <div className="grid grid-cols-3 gap-2">
                  <div className="col-span-2">
                    <label
                      htmlFor="search-domain-input"
                      className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--sl-ink-subtle)] mb-1"
                    >
                      {t('playground.searchDomainLabel')}
                    </label>
                    <input
                      id="search-domain-input"
                      type="text"
                      value={searchDomain}
                      onChange={(e) => setSearchDomain(e.target.value)}
                      placeholder={t('playground.searchDomainPlaceholder')}
                      className="w-full px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
                    />
                  </div>
                  <div>
                    <label
                      htmlFor="search-topk-input"
                      className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--sl-ink-subtle)] mb-1"
                    >
                      {t('playground.searchTopKLabel')}
                    </label>
                    <input
                      id="search-topk-input"
                      type="number"
                      min={1}
                      max={20}
                      value={searchTopK}
                      onChange={(e) =>
                        setSearchTopK(Math.max(1, Math.min(20, Number(e.target.value) || 5)))
                      }
                      className="w-full px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
                    />
                  </div>
                </div>

                <button
                  type="submit"
                  data-testid="search-submit-btn"
                  disabled={!searchQueryText.trim() || searchMutation.isPending}
                  className="w-full inline-flex items-center justify-center gap-1.5 px-3 py-2 rounded-md bg-[var(--sl-accent)] hover:bg-[var(--sl-accent-hover)] text-white dark:text-[#0C1014] text-xs font-semibold transition-colors disabled:opacity-50"
                >
                  <Search className="w-3.5 h-3.5" />
                  <span>
                    {searchMutation.isPending
                      ? t('playground.searchingButton')
                      : t('playground.searchButton')}
                  </span>
                </button>
              </form>

              {searchMutation.error && (
                <div
                  role="alert"
                  className="flex items-start gap-2 px-3 py-2 rounded-md border border-[var(--sl-crimson)]/35 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] text-xs font-mono"
                >
                  <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
                  <span>{renderErrorMessage(searchMutation.error)}</span>
                </div>
              )}

              {searchResults?.degraded && (
                <div className="flex items-start gap-2 px-3 py-2 rounded-md border border-[var(--sl-amber)]/35 bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] text-xs">
                  <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
                  <span>{t('playground.searchDegradedBanner')}</span>
                </div>
              )}

              {!searchResults && !searchMutation.isPending && (
                <p className="text-xs text-[var(--sl-ink-subtle)] font-mono">
                  {t('playground.searchEmptyPrompt')}
                </p>
              )}

              {searchResults && totalHits === 0 && (
                <p className="text-xs text-[var(--sl-ink-muted)] font-mono">
                  {t('playground.searchNoHits')}
                </p>
              )}

              {searchResults && totalHits > 0 && (
                <div className="space-y-3 max-h-[380px] overflow-y-auto pr-1">
                  {/* Entities */}
                  {searchResults.entities.length > 0 && (
                    <div className="space-y-1.5">
                      <div className="text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)] flex items-center gap-1.5">
                        <Box className="w-3 h-3 text-[var(--sl-accent)]" />
                        <span>
                          {t('playground.groupEntities')} ({searchResults.entities.length})
                        </span>
                      </div>
                      {searchResults.entities.map((ent) => (
                        <button
                          key={`ent-${ent.domain}-${ent.name}`}
                          type="button"
                          data-testid={`search-hit-entity-${ent.name}`}
                          onClick={() => handleEntityHitClick(ent)}
                          className="w-full text-left p-2.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] transition-colors space-y-1.5"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-mono text-xs font-bold text-[var(--sl-ink)]">
                              {ent.domain}.{ent.name}
                            </span>
                            <HitScorePills hit={ent} />
                          </div>
                          {ent.summary && (
                            <p className="text-xs text-[var(--sl-ink-muted)] line-clamp-2">
                              {ent.summary}
                            </p>
                          )}
                          <div className="flex items-center justify-between text-[10px] font-mono text-[var(--sl-accent)]">
                            <span>{ent.dimensions.slice(0, 4).join(', ')}</span>
                            <span className="inline-flex items-center gap-0.5">
                              <span>{t('playground.inspectHit')}</span>
                              <ArrowRight className="w-3 h-3" />
                            </span>
                          </div>
                        </button>
                      ))}
                    </div>
                  )}

                  {/* Metrics */}
                  {searchResults.metrics.length > 0 && (
                    <div className="space-y-1.5">
                      <div className="text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)] flex items-center gap-1.5">
                        <Hash className="w-3 h-3 text-[var(--sl-emerald)]" />
                        <span>
                          {t('playground.groupMetrics')} ({searchResults.metrics.length})
                        </span>
                      </div>
                      {searchResults.metrics.map((met) => (
                        <button
                          key={`met-${met.domain}-${met.name}`}
                          type="button"
                          data-testid={`search-hit-metric-${met.name}`}
                          onClick={() => handleMetricHitClick(met)}
                          className="w-full text-left p-2.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] transition-colors space-y-1.5"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-mono text-xs font-bold text-[var(--sl-ink)]">
                              {met.name}
                              {met.type ? (
                                <span className="ml-1.5 font-normal text-[var(--sl-ink-subtle)]">
                                  ({met.type})
                                </span>
                              ) : null}
                            </span>
                            <HitScorePills hit={met} />
                          </div>
                          {met.description && (
                            <p className="text-xs text-[var(--sl-ink-muted)] line-clamp-2">
                              {met.description}
                            </p>
                          )}
                        </button>
                      ))}
                    </div>
                  )}

                  {/* Glossary */}
                  {searchResults.glossary.length > 0 && (
                    <div className="space-y-1.5">
                      <div className="text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)] flex items-center gap-1.5">
                        <BookOpen className="w-3 h-3 text-[var(--sl-amber)]" />
                        <span>
                          {t('playground.groupGlossary')} ({searchResults.glossary.length})
                        </span>
                      </div>
                      {searchResults.glossary.map((item) => (
                        <button
                          key={`glo-${item.domain}-${item.term}`}
                          type="button"
                          data-testid={`search-hit-glossary-${item.term}`}
                          onClick={() => handleGlossaryHitClick(item)}
                          className="w-full text-left p-2.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] transition-colors space-y-1"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-mono text-xs font-bold text-[var(--sl-ink)]">
                              {item.term}
                            </span>
                            <HitScorePills hit={item} />
                          </div>
                          {item.definition && (
                            <p className="text-xs text-[var(--sl-ink-muted)]">
                              {item.definition}
                            </p>
                          )}
                        </button>
                      ))}
                    </div>
                  )}

                  {/* Verified Queries */}
                  {searchResults.verified_queries.length > 0 && (
                    <div className="space-y-1.5">
                      <div className="text-[11px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)] flex items-center gap-1.5">
                        <Sparkles className="w-3 h-3 text-[var(--sl-accent)]" />
                        <span>
                          {t('playground.groupVerifiedQueries')} (
                          {searchResults.verified_queries.length})
                        </span>
                      </div>
                      {searchResults.verified_queries.map((vq) => (
                        <button
                          key={`vq-${vq.domain}-${vq.id}`}
                          type="button"
                          data-testid={`search-hit-vq-${vq.id}`}
                          onClick={() => handleVerifiedQueryClick(vq)}
                          className="w-full text-left p-2.5 rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] transition-colors space-y-1"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <span className="text-xs font-semibold text-[var(--sl-ink)]">
                              {vq.question}
                            </span>
                            <HitScorePills hit={vq} />
                          </div>
                          <div className="flex items-center justify-between text-[10px] font-mono text-[var(--sl-accent)]">
                            <span>metrics: {vq.metrics.join(', ')}</span>
                            <span>{t('playground.loadSampleDsl')} →</span>
                          </div>
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>
          </section>

          {/* STEP 2: get_model_details */}
          <section className="sl-card rounded-lg overflow-hidden" data-testid="step-2-details">
            <div className="px-4 py-3 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex items-center justify-between gap-2">
              <span className="font-mono text-[11px] px-2 py-0.5 rounded bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] font-semibold">
                {t('playground.step2Tag')}
              </span>
              <span className="text-xs font-semibold text-[var(--sl-ink-muted)]">
                {t('playground.step2Title')}
              </span>
            </div>

            <div className="p-4 space-y-3">
              <form onSubmit={handleDetailsFormSubmit} className="space-y-2.5">
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                  <div>
                    <label
                      htmlFor="details-entities-input"
                      className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--sl-ink-subtle)] mb-1"
                    >
                      {t('playground.detailsEntitiesLabel')}
                    </label>
                    <input
                      id="details-entities-input"
                      type="text"
                      value={entityNamesInput}
                      onChange={(e) => setEntityNamesInput(e.target.value)}
                      placeholder="orders, customers"
                      className="w-full px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
                    />
                  </div>
                  <div>
                    <label
                      htmlFor="details-metrics-input"
                      className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--sl-ink-subtle)] mb-1"
                    >
                      {t('playground.detailsMetricsLabel')}
                    </label>
                    <input
                      id="details-metrics-input"
                      type="text"
                      value={metricNamesInput}
                      onChange={(e) => setMetricNamesInput(e.target.value)}
                      placeholder="net_revenue"
                      className="w-full px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
                    />
                  </div>
                </div>

                <div className="flex gap-2">
                  <input
                    type="text"
                    aria-label={t('playground.searchDomainLabel')}
                    value={detailsDomain}
                    onChange={(e) => setDetailsDomain(e.target.value)}
                    placeholder={t('playground.searchDomainPlaceholder')}
                    className="flex-1 px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
                  />
                  <button
                    type="submit"
                    data-testid="fetch-details-btn"
                    disabled={detailsMutation.isPending}
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border border-[var(--sl-accent)] bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] hover:bg-[var(--sl-accent)] hover:text-white dark:hover:text-[#0C1014] text-xs font-semibold transition-colors disabled:opacity-50"
                  >
                    <Layers className="w-3.5 h-3.5" />
                    <span>
                      {detailsMutation.isPending
                        ? t('playground.detailsFetchingButton')
                        : t('playground.detailsFetchButton')}
                    </span>
                  </button>
                </div>
              </form>

              {detailsMutation.error && (
                <div
                  role="alert"
                  className="flex items-start gap-2 px-3 py-2 rounded-md border border-[var(--sl-crimson)]/35 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] text-xs font-mono"
                >
                  <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
                  <span>{renderErrorMessage(detailsMutation.error)}</span>
                </div>
              )}

              {!detailsMutation.data && !detailsMutation.isPending && (
                <p className="text-xs text-[var(--sl-ink-subtle)] font-mono">
                  {t('playground.detailsEmptyPrompt')}
                </p>
              )}

              {detailsMutation.data && (
                <div className="space-y-3 max-h-[420px] overflow-y-auto pr-1">
                  {/* Entities */}
                  {detailsMutation.data.entities.map((ent) => (
                    <div
                      key={`${ent.domain}.${ent.name}`}
                      data-testid={`detail-entity-${ent.name}`}
                      className="rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] p-3 space-y-2.5"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="font-mono text-xs font-bold text-[var(--sl-ink)]">
                          {ent.domain}.{ent.name}
                          {ent.display_name ? (
                            <span className="ml-1.5 font-sans font-normal text-[var(--sl-ink-muted)]">
                              ({ent.display_name})
                            </span>
                          ) : null}
                        </div>
                        <div className="flex flex-wrap gap-1.5 font-mono text-[10px]">
                          <span className="px-1.5 py-0.5 rounded border border-[var(--sl-border)] bg-[var(--sl-surface)] text-[var(--sl-ink-muted)]">
                            {t('playground.detailsPrimaryKey')}: {ent.primary_key}
                          </span>
                          {ent.default_time_dimension && (
                            <span className="px-1.5 py-0.5 rounded border border-[var(--sl-border)] bg-[var(--sl-surface)] text-[var(--sl-ink-muted)]">
                              {t('playground.detailsDefaultTime')}:{' '}
                              {ent.default_time_dimension}
                            </span>
                          )}
                        </div>
                      </div>

                      {ent.partition?.required && (
                        <div className="flex flex-wrap items-center gap-1.5 px-2.5 py-1.5 rounded border border-[var(--sl-amber)]/35 bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] text-[11px] font-mono">
                          <Clock className="w-3.5 h-3.5 shrink-0" />
                          <span className="font-semibold">
                            {t('playground.detailsPartitionRequired')}:
                          </span>
                          <span>
                            {ent.partition.dimension ?? ent.partition.column}
                          </span>
                          {ent.partition.max_range_days && (
                            <span>
                              ({t('playground.detailsPartitionMaxDays')}:{' '}
                              {ent.partition.max_range_days}{' '}
                              {t('playground.detailsPartitionDaysUnit')})
                            </span>
                          )}
                        </div>
                      )}

                      {ent.caveats.length > 0 && (
                        <div
                          data-testid={`caveats-${ent.name}`}
                          className="rounded border border-[var(--sl-amber)]/35 bg-[var(--sl-amber-soft)] p-2.5 space-y-1"
                        >
                          <div className="flex items-center gap-1.5 text-[11px] font-bold text-[var(--sl-amber)]">
                            <AlertTriangle className="w-3.5 h-3.5" />
                            <span>{t('playground.detailsCaveatsTitle')}</span>
                          </div>
                          <ul className="list-disc pl-4 space-y-0.5 text-xs text-[var(--sl-ink)]">
                            {ent.caveats.map((cav, idx) => (
                              <li key={idx}>{cav}</li>
                            ))}
                          </ul>
                        </div>
                      )}

                      {/* Dimensions */}
                      {ent.dimensions.length > 0 && (
                        <div className="space-y-1.5">
                          <div className="text-[10px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
                            {t('playground.detailsDimensions')} ({ent.dimensions.length})
                          </div>
                          <div className="space-y-1">
                            {ent.dimensions.map((dim) => (
                              <div
                                key={dim.name}
                                className="flex flex-wrap items-center justify-between gap-2 px-2 py-1.5 rounded border border-[var(--sl-border)] bg-[var(--sl-surface)] text-xs"
                              >
                                <div className="min-w-0">
                                  <div className="flex items-center gap-1.5 font-mono">
                                    <span className="font-semibold text-[var(--sl-ink)]">
                                      {dim.name}
                                    </span>
                                    <span className="text-[10px] px-1 py-0.5 rounded bg-[var(--sl-bg)] text-[var(--sl-ink-subtle)]">
                                      {dim.type}
                                    </span>
                                    {dim.allow_live_lookup && (
                                      <span className="text-[10px] px-1 py-0.5 rounded bg-[var(--sl-accent-soft)] text-[var(--sl-accent)]">
                                        {t('playground.detailsLiveLookup')}
                                      </span>
                                    )}
                                  </div>
                                  {dim.enum_preview.length > 0 && (
                                    <div className="mt-0.5 text-[10px] font-mono text-[var(--sl-ink-subtle)] truncate">
                                      {dim.enum_preview.map((e) => e.value).join(', ')}
                                    </div>
                                  )}
                                </div>
                                <div className="flex items-center gap-1 shrink-0">
                                  <button
                                    type="button"
                                    onClick={() =>
                                      handleAddDimensionToDsl(
                                        ent.domain,
                                        ent.name,
                                        dim.name,
                                      )
                                    }
                                    className="px-1.5 py-0.5 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] font-mono text-[10px]"
                                  >
                                    {t('playground.detailsAddDim')}
                                  </button>
                                  {(dim.type === 'date' ||
                                    dim.type === 'datetime' ||
                                    dim.type === 'timestamptz' ||
                                    dim.granularity.length > 0) && (
                                    <button
                                      type="button"
                                      onClick={() =>
                                        handleSetTimeDimension(
                                          ent.domain,
                                          ent.name,
                                          dim.name,
                                        )
                                      }
                                      className="px-1.5 py-0.5 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] font-mono text-[10px]"
                                    >
                                      {t('playground.detailsAddTimeDim')}
                                    </button>
                                  )}
                                  <button
                                    type="button"
                                    data-testid={`lookup-dim-${ent.name}-${dim.name}`}
                                    onClick={() =>
                                      handleLookupFromDimension(
                                        ent.domain,
                                        ent.name,
                                        dim.name,
                                      )
                                    }
                                    className="px-1.5 py-0.5 rounded border border-[var(--sl-accent)]/40 bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] hover:bg-[var(--sl-accent)] hover:text-white dark:hover:text-[#0C1014] font-mono text-[10px] font-semibold transition-colors"
                                  >
                                    {t('playground.detailsLookupValues')}
                                  </button>
                                </div>
                              </div>
                            ))}
                          </div>
                        </div>
                      )}

                      {/* Relationships */}
                      {ent.relationships.length > 0 && (
                        <div className="space-y-1">
                          <div className="text-[10px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)] flex items-center gap-1">
                            <GitFork className="w-3 h-3" />
                            <span>{t('playground.detailsRelationships')}</span>
                          </div>
                          <div className="flex flex-wrap gap-1.5">
                            {ent.relationships.map((rel) => (
                              <span
                                key={rel.edge_name}
                                className="font-mono text-[10px] px-2 py-0.5 rounded border border-[var(--sl-border)] bg-[var(--sl-surface)] text-[var(--sl-ink-muted)]"
                              >
                                {rel.source_entity} → {rel.target_entity} ({rel.cardinality} ·{' '}
                                {rel.join_type} · role:{rel.role_prefix})
                              </span>
                            ))}
                          </div>
                        </div>
                      )}
                    </div>
                  ))}

                  {/* Metrics */}
                  {detailsMutation.data.metrics.length > 0 && (
                    <div className="space-y-1.5">
                      <div className="text-[10px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
                        {t('playground.detailsMetrics')} (
                        {detailsMutation.data.metrics.length})
                      </div>
                      {detailsMutation.data.metrics.map((met) => (
                        <div
                          key={`${met.domain}.${met.name}`}
                          data-testid={`detail-metric-${met.name}`}
                          className="rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] p-2.5 flex items-start justify-between gap-2"
                        >
                          <div className="min-w-0 space-y-1">
                            <div className="flex flex-wrap items-center gap-1.5 font-mono text-xs">
                              <span className="font-bold text-[var(--sl-ink)]">
                                {met.name}
                              </span>
                              <span className="text-[10px] px-1.5 py-0.5 rounded bg-[var(--sl-surface)] border border-[var(--sl-border)] text-[var(--sl-ink-muted)]">
                                {met.type}
                              </span>
                              {met.non_additive && (
                                <span className="text-[10px] px-1.5 py-0.5 rounded bg-[var(--sl-amber-soft)] text-[var(--sl-amber)]">
                                  {t('playground.detailsNonAdditive')}
                                </span>
                              )}
                              {met.unit && (
                                <span className="text-[10px] text-[var(--sl-ink-subtle)]">
                                  [{met.unit}]
                                </span>
                              )}
                            </div>
                            {(met.expression || met.base_expression) && (
                              <div className="font-mono text-[11px] text-[var(--sl-ink-muted)] break-all">
                                {met.expression ?? met.base_expression}
                              </div>
                            )}
                          </div>
                          <button
                            type="button"
                            onClick={() => handleAddMetricToDsl(met.domain, met.name)}
                            className="shrink-0 inline-flex items-center gap-0.5 px-2 py-1 rounded border border-[var(--sl-accent)]/40 bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] hover:bg-[var(--sl-accent)] hover:text-white dark:hover:text-[#0C1014] font-mono text-[10px] font-semibold transition-colors"
                          >
                            <Plus className="w-3 h-3" />
                            <span>{t('playground.detailsAddMetric')}</span>
                          </button>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              )}
            </div>
          </section>

          {/* STEP 3: lookup_dimension_values */}
          <section className="sl-card rounded-lg overflow-hidden" data-testid="step-3-lookup">
            <div className="px-4 py-3 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] flex items-center justify-between gap-2">
              <span className="font-mono text-[11px] px-2 py-0.5 rounded bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] font-semibold">
                {t('playground.step3Tag')}
              </span>
              <span className="text-xs font-semibold text-[var(--sl-ink-muted)]">
                {t('playground.step3Title')}
              </span>
            </div>

            <div className="p-4 space-y-3">
              <form onSubmit={handleLookupSubmit} className="space-y-2.5">
                <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                  <div>
                    <label
                      htmlFor="lookup-domain-input"
                      className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--sl-ink-subtle)] mb-1"
                    >
                      {t('playground.lookupDomainLabel')}
                    </label>
                    <input
                      id="lookup-domain-input"
                      type="text"
                      value={lookupDomain}
                      onChange={(e) => setLookupDomain(e.target.value)}
                      placeholder={t('playground.searchDomainPlaceholder')}
                      className="w-full px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
                    />
                  </div>
                  <div>
                    <label
                      htmlFor="lookup-entity-input"
                      className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--sl-ink-subtle)] mb-1"
                    >
                      {t('playground.lookupEntityLabel')}
                    </label>
                    <input
                      id="lookup-entity-input"
                      type="text"
                      value={lookupEntity}
                      onChange={(e) => setLookupEntity(e.target.value)}
                      placeholder={t('playground.lookupEntityPlaceholder')}
                      className="w-full px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
                    />
                  </div>
                  <div>
                    <label
                      htmlFor="lookup-dimension-input"
                      className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--sl-ink-subtle)] mb-1"
                    >
                      {t('playground.lookupDimensionLabel')}
                    </label>
                    <input
                      id="lookup-dimension-input"
                      type="text"
                      value={lookupDimension}
                      onChange={(e) => setLookupDimension(e.target.value)}
                      placeholder={t('playground.lookupDimensionPlaceholder')}
                      className="w-full px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
                    />
                  </div>
                </div>

                <div className="grid grid-cols-4 gap-2 items-end">
                  <div className="col-span-3">
                    <label
                      htmlFor="lookup-keyword-input"
                      className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--sl-ink-subtle)] mb-1"
                    >
                      {t('playground.lookupKeywordLabel')}
                    </label>
                    <input
                      id="lookup-keyword-input"
                      type="text"
                      value={lookupKeyword}
                      onChange={(e) => setLookupKeyword(e.target.value)}
                      placeholder={t('playground.lookupKeywordPlaceholder')}
                      className="w-full px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs text-[var(--sl-ink)]"
                    />
                  </div>
                  <div>
                    <label
                      htmlFor="lookup-limit-input"
                      className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--sl-ink-subtle)] mb-1"
                    >
                      {t('playground.lookupLimitLabel')}
                    </label>
                    <input
                      id="lookup-limit-input"
                      type="number"
                      min={1}
                      max={100}
                      value={lookupLimit}
                      onChange={(e) =>
                        setLookupLimit(
                          Math.max(1, Math.min(100, Number(e.target.value) || 10)),
                        )
                      }
                      className="w-full px-2.5 py-1.5 rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
                    />
                  </div>
                </div>

                <button
                  type="submit"
                  data-testid="lookup-submit-btn"
                  disabled={
                    !lookupEntity.trim() ||
                    !lookupDimension.trim() ||
                    lookupMutation.isPending
                  }
                  className="w-full inline-flex items-center justify-center gap-1.5 px-3 py-2 rounded-md border border-[var(--sl-accent)] bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] hover:bg-[var(--sl-accent)] hover:text-white dark:hover:text-[#0C1014] text-xs font-semibold transition-colors disabled:opacity-50"
                >
                  <Tag className="w-3.5 h-3.5" />
                  <span>
                    {lookupMutation.isPending
                      ? t('playground.lookingUpButton')
                      : t('playground.lookupButton')}
                  </span>
                </button>
              </form>

              {lookupMutation.error && (
                <div
                  role="alert"
                  className="flex items-start gap-2 px-3 py-2 rounded-md border border-[var(--sl-crimson)]/35 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] text-xs font-mono"
                >
                  <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" />
                  <span>{renderErrorMessage(lookupMutation.error)}</span>
                </div>
              )}

              {!lookupResults && !lookupMutation.isPending && (
                <p className="text-xs text-[var(--sl-ink-subtle)] font-mono">
                  {t('playground.lookupEmptyPrompt')}
                </p>
              )}

              {lookupResults && lookupResults.matches.length === 0 && (
                <p className="text-xs text-[var(--sl-ink-muted)] font-mono">
                  {t('playground.lookupNoMatches')}
                </p>
              )}

              {lookupResults && lookupResults.matches.length > 0 && (
                <div
                  data-testid="enum-match-list"
                  className="space-y-2 max-h-[260px] overflow-y-auto pr-1"
                >
                  {lookupResults.matches.map((match) => {
                    const pct = Math.round(match.confidence * 100);
                    return (
                      <div
                        key={`${match.source}-${match.value}`}
                        className="rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] p-2.5 space-y-2"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex items-center gap-2">
                            <CheckCircle2 className="w-3.5 h-3.5 text-[var(--sl-emerald)]" />
                            <span className="font-mono text-xs font-bold text-[var(--sl-ink)]">
                              {match.value}
                            </span>
                            <span
                              className={`font-mono text-[10px] font-semibold px-1.5 py-0.5 rounded border ${sourceBadgeClass(match.source)}`}
                            >
                              {match.source}
                            </span>
                          </div>

                          <button
                            type="button"
                            data-testid={`use-filter-${match.value}`}
                            onClick={() =>
                              handleUseMatchAsFilter(
                                lookupResults.entity,
                                lookupResults.dimension,
                                match.value,
                              )
                            }
                            className="inline-flex items-center gap-1 px-2 py-1 rounded border border-[var(--sl-accent)]/40 bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] hover:bg-[var(--sl-accent)] hover:text-white dark:hover:text-[#0C1014] text-[11px] font-semibold transition-colors"
                          >
                            <Filter className="w-3 h-3" />
                            <span>{t('playground.lookupUseAsFilter')}</span>
                          </button>
                        </div>

                        <div className="flex items-center gap-3 text-[11px]">
                          <div className="flex items-center gap-1.5 flex-1 min-w-0">
                            <span className="font-mono text-[10px] text-[var(--sl-ink-subtle)] shrink-0">
                              {t('playground.lookupConfidence')}: {pct}%
                            </span>
                            <div className="h-1.5 flex-1 rounded-full bg-[var(--sl-border)] overflow-hidden">
                              <div
                                className="h-full rounded-full bg-[var(--sl-accent)]"
                                style={{ width: `${Math.max(4, pct)}%` }}
                              />
                            </div>
                          </div>

                          {match.aliases.length > 0 && (
                            <span className="text-[10px] font-mono text-[var(--sl-ink-muted)] truncate">
                              {t('playground.lookupAliases')}:{' '}
                              {match.aliases.join(', ')}
                            </span>
                          )}
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          </section>
        </div>

        {/* Right Column: Step 4 DSL Builder & Result Panel */}
        <div className="min-w-0 xl:col-span-7 space-y-5">
          <div role="group" aria-label={t('playground.queryMode')} className="inline-flex max-w-full rounded-md border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] p-0.5">
            {(['governed', 'exploratory', 'ask'] as const).map((mode) => (
              <button
                key={mode}
                type="button"
                aria-pressed={queryMode === mode}
                data-testid={`playground-mode-${mode}`}
                onClick={() => setQueryMode(mode)}
                className={`rounded px-3 py-1.5 text-xs font-medium transition-colors focus-visible:outline-[var(--sl-accent)] ${queryMode === mode
                  ? 'bg-[var(--sl-surface)] text-[var(--sl-accent)] shadow-xs'
                  : 'text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]'}`}
              >
                {t(mode === 'governed'
                  ? 'playground.governedMode'
                  : mode === 'exploratory'
                    ? 'playground.exploratoryMode'
                    : 'playground.askMode')}
              </button>
            ))}
          </div>
          {queryMode === 'ask' && <AgentAskPanel />}
          {queryMode === 'governed' ? <>
            <DslBuilderPanel
              dsl={dsl}
              onChange={setDsl}
              onExecute={handleExecuteDsl}
              isExecuting={executeMutation.isPending}
              availableMetrics={availableMetrics}
              availableDimensions={availableDimensions}
              mode={dslEditorMode}
              onModeChange={setDslEditorMode}
            />
            <QueryResultPanel
              result={executeMutation.data ?? null}
              error={executeMutation.error ?? null}
              isLoading={executeMutation.isPending}
              canViewCompiledSql={Boolean(caller?.can_view_compiled_sql)}
              onOpenJsonEditor={() => setDslEditorMode('json')}
            />
          </> : <>
            <ExploratoryDslBuilderPanel
              dsl={exploratoryDsl}
              onChange={setExploratoryDsl}
              onExecute={handleExecuteExploratoryDsl}
              isExecuting={executeExploratoryMutation.isPending}
              metadata={detailsMutation.data?.exploratory}
            />
            <QueryResultPanel
              result={null}
              exploratoryResult={executeExploratoryMutation.data ?? null}
              error={executeExploratoryMutation.error ?? null}
              isLoading={executeExploratoryMutation.isPending}
              canViewCompiledSql={Boolean(caller?.can_view_compiled_sql)}
            />
          </>}

        </div>
      </div>
    </div>
  );
}
