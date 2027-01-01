import { lazy, Suspense, useEffect, useMemo, useState } from 'react';
import { useI18n } from '../../lib/i18n';
import { useTheme, type Theme } from '../../lib/theme';
import { buildChartOption, type ChartPalette } from './chartOption';
import { buildChartModel, chartCapabilities, type ChartableResult, type ChartKind } from './chartSpec';

const EChartsBlock = lazy(() => import('./EChartsBlock'));

const KIND_KEY = {
  bar: 'agent.chartBar',
  line: 'agent.chartLine',
  pie: 'agent.chartPie',
} as const;

const FONT_STACK =
  '"Plus Jakarta Sans", "Noto Sans SC", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif';

/** Theme colors resolved to literals: a canvas cannot read CSS variables. Falls back to the palette from index.css. */
export function readChartPalette(theme: Theme): ChartPalette {
  const styles = getComputedStyle(document.documentElement);
  const read = (name: string, light: string, dark: string) =>
    styles.getPropertyValue(name).trim() || (theme === 'dark' ? dark : light);
  const accent = read('--sl-accent', '#0D6E6E', '#2DD4BF');
  return {
    font: FONT_STACK,
    surface: read('--sl-surface', '#FFFFFF', '#131920'),
    ink: read('--sl-ink', '#121619', '#E8EDF2'),
    inkMuted: read('--sl-ink-muted', '#525B63', '#9AA7B4'),
    inkSubtle: read('--sl-ink-subtle', '#78828A', '#6E7D8C'),
    border: read('--sl-border', '#E2E4DF', '#1F2933'),
    gridLine: read('--sl-grid-line', 'rgba(18, 22, 25, 0.045)', 'rgba(232, 237, 242, 0.035)'),
    accent,
    series: [
      accent,
      read('--sl-amber', '#B45309', '#FBBF24'),
      read('--sl-crimson', '#BE123C', '#FB7185'),
      read('--sl-emerald', '#047857', '#34D399'),
      read('--sl-ink-muted', '#525B63', '#9AA7B4'),
      read('--sl-accent-hover', '#095656', '#14B8A6'),
    ],
  };
}

/**
 * The chart for one turn's executed result, inferred from the typed columns rather than asked of the model,
 * so its numbers are always the ones the query returned. Renders nothing when the result cannot be drawn.
 */
export function AgentChart({ result }: { result: ChartableResult }) {
  const { t, locale } = useI18n();
  const { theme } = useTheme();
  const capabilities = useMemo(() => chartCapabilities(result), [result]);
  const [preferred, setPreferred] = useState<ChartKind | null>(null);
  const kind =
    preferred && capabilities?.kinds.includes(preferred) ? preferred : (capabilities?.kinds[0] ?? null);
  const model = useMemo(() => (kind ? buildChartModel(result, kind) : null), [result, kind]);
  const [palette, setPalette] = useState(() => readChartPalette(theme));
  useEffect(() => {
    // ThemeProvider flips the `dark` class in an effect of its own, which runs after this one;
    // the variables are read again on the next tick, once they hold the new theme's values.
    const timer = setTimeout(() => setPalette(readChartPalette(theme)), 0);
    return () => clearTimeout(timer);
  }, [theme]);
  const text = useMemo(
    () => ({
      locale,
      saveAsImage: t('agent.chartSaveAsImage'),
      dataView: t('agent.chartDataView'),
      dataViewClose: t('agent.chartDataViewClose'),
      dataViewRefresh: t('agent.chartDataViewRefresh'),
      fileName: t('agent.chartFileName'),
    }),
    [locale, t],
  );
  const option = useMemo(() => (model ? buildChartOption(model, palette, text) : null), [model, palette, text]);

  if (!capabilities || !model || !option) return null;

  return (
    <div
      className="overflow-hidden rounded-lg border border-[var(--sl-border)] bg-[var(--sl-surface)]"
      data-testid="agent-chart"
      data-chart-kind={kind}
    >
      <div className="flex flex-wrap items-center gap-2 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] px-2.5 py-1.5">
        <div
          role="group"
          aria-label={t('agent.chartType')}
          className="inline-flex rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] p-0.5"
        >
          {capabilities.kinds.map((candidate) => (
            <button
              key={candidate}
              type="button"
              aria-pressed={candidate === kind}
              onClick={() => setPreferred(candidate)}
              className={`rounded px-2 py-0.5 text-[11px] font-medium ${
                candidate === kind
                  ? 'bg-[var(--sl-surface)] text-[var(--sl-accent)] shadow-sm'
                  : 'text-[var(--sl-ink-muted)] hover:text-[var(--sl-ink)]'
              }`}
              data-testid={`agent-chart-kind-${candidate}`}
            >
              {t(KIND_KEY[candidate])}
            </button>
          ))}
        </div>
        {model.truncated && (
          <span className="ml-auto text-[11px] text-[var(--sl-amber)]">{t('playground.resultTruncatedTitle')}</span>
        )}
      </div>
      <Suspense fallback={<div className="h-64 w-full" />}>
        <EChartsBlock option={option} ariaLabel={t('agent.chartTitle')} />
      </Suspense>
    </div>
  );
}
