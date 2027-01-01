import type { EChartsCoreOption } from 'echarts/core';
import type { ChartModel } from './chartSpec';

/** Resolved theme colors and UI strings for one chart; built outside so the option stays a plain object. */
export interface ChartPalette {
  font: string;
  surface: string;
  ink: string;
  inkMuted: string;
  inkSubtle: string;
  border: string;
  gridLine: string;
  accent: string;
  /** Categorical colors, one per series. */
  series: string[];
}

export interface ChartText {
  locale: string;
  saveAsImage: string;
  dataView: string;
  dataViewClose: string;
  dataViewRefresh: string;
  /** Base name of the downloaded PNG. */
  fileName: string;
}

/** Series whose peak is this much smaller than the largest one start toggled off; the legend brings them back. */
const SCALE_RATIO = 100;

/** Axis labels: 2.5k, 1.2M. */
export function formatCompact(value: number): string {
  const abs = Math.abs(value);
  const divisors: Array<[number, string]> = [
    [1e9, 'B'],
    [1e6, 'M'],
    [1e3, 'k'],
  ];
  for (const [size, suffix] of divisors) {
    if (abs >= size) return `${Number((value / size).toFixed(1))}${suffix}`;
  }
  return `${Number(value.toFixed(2))}`;
}

function formatValue(value: unknown, locale: string): string {
  const parsed = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(parsed) ? parsed.toLocaleString(locale, { maximumFractionDigits: 6 }) : '—';
}

/** Legend entries that would be invisible next to the largest series stay off until the reader enables them. */
export function initiallyHidden(model: ChartModel): string[] {
  if (model.series.length < 2) return [];
  const peaks = model.series.map((series) => Math.max(0, ...series.values.map((value) => value ?? 0)));
  const largest = Math.max(...peaks);
  if (largest <= 0) return [];
  return model.series.filter((_, index) => peaks[index] > 0 && largest / peaks[index] > SCALE_RATIO).map((series) => series.name);
}

function escapeHtml(value: string): string {
  return value.replace(/[&<>"']/g, (char) => {
    switch (char) {
      case '&':
        return '&amp;';
      case '<':
        return '&lt;';
      case '>':
        return '&gt;';
      case '"':
        return '&quot;';
      default:
        return '&#39;';
    }
  });
}

/** The toolbox's data view as a real table: one column per series, one row per label. Labels are warehouse text. */
function dataViewTable(model: ChartModel, palette: ChartPalette, locale: string): string {
  const cell = 'padding:4px 10px;border-bottom:1px solid ' + palette.border;
  const head = ['', ...model.series.map((series) => series.name)]
    .map((name) => `<th style="${cell};text-align:left">${escapeHtml(name)}</th>`)
    .join('');
  const body = model.labels
    .map(
      (label, index) =>
        `<tr><td style="${cell}">${escapeHtml(label)}</td>${model.series
          .map((series) => `<td style="${cell};text-align:right">${formatValue(series.values[index], locale)}</td>`)
          .join('')}</tr>`,
    )
    .join('');
  return `<table style="border-collapse:collapse;color:${palette.ink}"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
}

export function buildChartOption(model: ChartModel, palette: ChartPalette, text: ChartText): EChartsCoreOption {
  const toolbox = {
    show: true,
    right: 0,
    top: 0,
    iconStyle: { borderColor: palette.inkSubtle },
    emphasis: { iconStyle: { borderColor: palette.accent } },
    feature: {
      saveAsImage: {
        name: text.fileName,
        title: text.saveAsImage,
        backgroundColor: palette.surface,
        excludeComponents: ['toolbox'],
      },
      dataView: {
        title: text.dataView,
        lang: [text.dataView, text.dataViewClose, text.dataViewRefresh],
        readOnly: true,
        backgroundColor: palette.surface,
        textColor: palette.ink,
        textareaColor: palette.surface,
        buttonColor: palette.accent,
        optionToContent: () => dataViewTable(model, palette, text.locale),
      },
    },
  };
  const base = {
    animationDuration: 200,
    backgroundColor: 'transparent',
    textStyle: { fontFamily: palette.font },
    color: palette.series,
  };
  const tooltip = {
    backgroundColor: palette.surface,
    borderColor: palette.border,
    textStyle: { color: palette.ink, fontSize: 12 },
    valueFormatter: (value: unknown) => formatValue(value, text.locale),
  };

  if (model.kind === 'pie') {
    return {
      ...base,
      toolbox,
      tooltip: { ...tooltip, trigger: 'item' },
      legend: {
        bottom: 0,
        left: 'center',
        type: 'scroll',
        icon: 'roundRect',
        itemWidth: 10,
        itemHeight: 10,
        textStyle: { color: palette.inkMuted, fontSize: 11 },
      },
      series: [
        {
          type: 'pie',
          radius: ['38%', '66%'],
          center: ['50%', '44%'],
          avoidLabelOverlap: true,
          itemStyle: { borderColor: palette.surface, borderWidth: 2 },
          label: { show: false },
          emphasis: {
            label: { show: true, fontSize: 13, fontWeight: 600, color: palette.ink, formatter: '{b}\n{d}%' },
          },
          data: model.labels.map((name, index) => ({ name, value: model.series[0].values[index] })),
        },
      ],
    };
  }

  const hidden = initiallyHidden(model);
  const isLine = model.kind === 'line';
  return {
    ...base,
    toolbox,
    tooltip: { ...tooltip, trigger: 'axis', axisPointer: { type: isLine ? 'line' : 'shadow' } },
    legend: {
      top: 0,
      left: 0,
      type: 'scroll',
      icon: 'roundRect',
      itemWidth: 10,
      itemHeight: 10,
      textStyle: { color: palette.inkMuted, fontSize: 11 },
      selected: Object.fromEntries(hidden.map((name) => [name, false])),
    },
    grid: { left: 8, right: 16, top: 44, bottom: 8, containLabel: true },
    xAxis: {
      type: 'category',
      data: model.labels,
      boundaryGap: !isLine,
      axisLine: { lineStyle: { color: palette.border } },
      axisTick: { show: false },
      axisLabel: { color: palette.inkMuted, fontSize: 11, hideOverlap: true },
    },
    yAxis: {
      type: 'value',
      axisLine: { show: false },
      axisTick: { show: false },
      splitLine: { lineStyle: { color: palette.gridLine } },
      axisLabel: { color: palette.inkSubtle, fontSize: 11, formatter: formatCompact },
    },
    series: model.series.map((series) => ({
      name: series.name,
      type: model.kind,
      data: series.values,
      barMaxWidth: 36,
      showSymbol: model.labels.length <= 40,
      symbolSize: 5,
      lineStyle: { width: 2 },
      areaStyle: model.series.length === 1 ? { opacity: 0.08 } : undefined,
    })),
  };
}
