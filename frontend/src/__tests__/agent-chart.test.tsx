import { render } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { buildChartOption, formatCompact, initiallyHidden, type ChartPalette, type ChartText } from '../components/agent/chartOption';
import { buildChartModel, chartCapabilities, toChartNumber, type ChartableResult } from '../components/agent/chartSpec';

const palette: ChartPalette = {
  font: 'sans-serif',
  surface: '#ffffff',
  ink: '#121619',
  inkMuted: '#525b63',
  inkSubtle: '#78828a',
  border: '#e2e4df',
  gridLine: 'rgba(0, 0, 0, 0.05)',
  accent: '#0d6e6e',
  series: ['#0d6e6e', '#b45309', '#be123c'],
};

const text: ChartText = {
  locale: 'en-US',
  saveAsImage: 'Save as image',
  dataView: 'Data view',
  dataViewClose: 'Close',
  dataViewRefresh: 'Refresh',
  fileName: 'chart',
};

const col = (name: string, role: string, type = 'string') => ({ name, role, type });

function result(columns: ReturnType<typeof col>[], rows: Record<string, unknown>[], overrides: Partial<ChartableResult> = {}): ChartableResult {
  return { columns, rows, is_truncated: false, dry_run: false, ...overrides };
}

const REGION_REVENUE = result(
  [col('region', 'dimension'), col('total_revenue', 'metric', 'decimal'), col('order_count', 'metric', 'integer')],
  [
    { region: 'NA', total_revenue: '2500.00', order_count: 1 },
    { region: 'APAC', total_revenue: '2000.50', order_count: 2 },
    { region: 'EMEA', total_revenue: '450.25', order_count: 1 },
  ],
);

describe('chart inference', () => {
  it('parses numbers and numeric strings, treating everything else as a gap', () => {
    expect(toChartNumber(42)).toBe(42);
    expect(toChartNumber('2500.00')).toBe(2500);
    expect(toChartNumber(' 1,234.5 ')).toBe(1234.5);
    expect(toChartNumber(10n)).toBe(10);
    for (const value of [null, undefined, '', '  ', 'n/a', Number.NaN, Number.POSITIVE_INFINITY, true, { n: 1 }]) {
      expect(toChartNumber(value)).toBeNull();
    }
  });

  it('is not chartable without rows, measures, or an axis column, or for a dry run', () => {
    expect(chartCapabilities(null)).toBeNull();
    expect(chartCapabilities(result([col('region', 'dimension')], [{ region: 'NA' }]))).toBeNull();
    // A lone metric has no axis: the number is better stated in prose.
    expect(chartCapabilities(result([col('gmv', 'metric', 'decimal')], [{ gmv: 42 }]))).toBeNull();
    expect(chartCapabilities(result([col('region', 'dimension'), col('gmv', 'metric', 'decimal')], []))).toBeNull();
    expect(chartCapabilities(result([col('region', 'dimension'), col('gmv', 'metric', 'decimal')], [{ region: 'NA', gmv: 1 }], { dry_run: true }))).toBeNull();
  });

  it('defaults a categorical breakdown to a bar chart and allows a pie for one non-negative metric with few slices', () => {
    const one = result([col('region', 'dimension'), col('gmv', 'metric', 'decimal')], [{ region: 'NA', gmv: 1 }, { region: 'APAC', gmv: 2 }]);
    expect(chartCapabilities(one)?.kinds).toEqual(['bar', 'pie']);
    // Two metrics cannot share a pie.
    expect(chartCapabilities(REGION_REVENUE)?.kinds).toEqual(['bar']);
    // Nor can a breakdown with a negative or nine-plus slices.
    const negative = result([col('region', 'dimension'), col('net', 'metric', 'decimal')], [{ region: 'A', net: 5 }, { region: 'B', net: -1 }]);
    expect(chartCapabilities(negative)?.kinds).toEqual(['bar']);
    const many = result(
      [col('region', 'dimension'), col('gmv', 'metric', 'decimal')],
      Array.from({ length: 9 }, (_, index) => ({ region: `r${index}`, gmv: index })),
    );
    expect(chartCapabilities(many)?.kinds).toEqual(['bar']);
  });

  it('draws a time dimension as a line by default and gives up past the readability caps', () => {
    const monthly = (count: number) =>
      result(
        [col('month', 'time_dimension', 'date'), col('gmv', 'metric', 'decimal')],
        Array.from({ length: count }, (_, index) => ({ month: `2026-${String(index + 1).padStart(2, '0')}-01`, gmv: index })),
      );
    expect(chartCapabilities(monthly(12))?.kinds).toEqual(['line', 'bar']);
    // Too many bars, still a readable line.
    expect(chartCapabilities(monthly(120))?.kinds).toEqual(['line']);
    expect(chartCapabilities(monthly(501))).toBeNull();

    const wide = (count: number) =>
      result(
        [col('region', 'dimension'), col('gmv', 'metric', 'decimal')],
        Array.from({ length: count }, (_, index) => ({ region: `r${index}`, gmv: index })),
      );
    // Fifty bars are still legible; fifty-one are not. A pie was never on the table for this many slices.
    expect(chartCapabilities(wide(50))?.kinds).toEqual(['bar']);
    expect(chartCapabilities(wide(51))).toBeNull();
  });

  it('treats exploratory aggregations as measures and falls back to the values when the type is unknown', () => {
    const exploratory = result([col('status', 'dimension'), col('n', 'aggregation', 'bigint')], [{ status: 'paid', n: 3 }]);
    expect(chartCapabilities(exploratory)?.kinds).toEqual(['bar', 'pie']);

    const untyped = result([col('status', 'dimension'), col('amount', 'metric', 'string')], [{ status: 'paid', amount: '12.5' }]);
    expect(chartCapabilities(untyped)?.kinds).toEqual(['bar', 'pie']);
    const textual = result([col('status', 'dimension'), col('label', 'metric', 'string')], [{ status: 'paid', label: 'n/a' }]);
    expect(chartCapabilities(textual)).toBeNull();
  });

  it('builds one series per metric from the returned values, in the query order', () => {
    const model = buildChartModel(REGION_REVENUE, 'bar');
    expect(model).toMatchObject({ kind: 'bar', isTime: false, truncated: false });
    expect(model?.labels).toEqual(['NA', 'APAC', 'EMEA']);
    expect(model?.series).toEqual([
      { name: 'total_revenue', values: [2500, 2000.5, 450.25] },
      { name: 'order_count', values: [1, 2, 1] },
    ]);
    expect(buildChartModel(REGION_REVENUE, 'pie')).toBeNull();
  });

  it('splits by a second dimension when it has a handful of values, and folds it into the label otherwise', () => {
    // The first dimension stays the axis; the second becomes one series per value.
    const byTier = result(
      [col('region', 'dimension'), col('tier', 'dimension'), col('gmv', 'metric', 'decimal')],
      [
        { region: 'NA', tier: 'gold', gmv: 10 },
        { region: 'NA', tier: 'silver', gmv: 5 },
        { region: 'APAC', tier: 'gold', gmv: 7 },
      ],
    );
    expect(buildChartModel(byTier, 'bar')).toMatchObject({
      labels: ['NA', 'APAC'],
      series: [
        { name: 'gold', values: [10, 7] },
        { name: 'silver', values: [5, null] },
      ],
    });
    // A grouped result is not single-series, so no pie.
    expect(chartCapabilities(byTier)?.kinds).toEqual(['bar']);

    const manyGroups = result(
      [col('region', 'dimension'), col('customer', 'dimension'), col('gmv', 'metric', 'decimal')],
      Array.from({ length: 11 }, (_, index) => ({ region: 'NA', customer: `c${index}`, gmv: index })),
    );
    expect(buildChartModel(manyGroups, 'bar')).toMatchObject({
      labels: Array.from({ length: 11 }, (_, index) => `NA / c${index}`),
      series: [{ name: 'gmv', values: Array.from({ length: 11 }, (_, index) => index) }],
    });

    // Two measures against a grouped dimension name each series by both.
    const two = result(
      [col('region', 'dimension'), col('tier', 'dimension'), col('gmv', 'metric', 'decimal'), col('n', 'metric', 'integer')],
      [
        { region: 'NA', tier: 'gold', gmv: 10, n: 1 },
        { region: 'APAC', tier: 'gold', gmv: 7, n: 2 },
        { region: 'NA', tier: 'silver', gmv: 4, n: 3 },
      ],
    );
    expect(buildChartModel(two, 'bar')?.series.map((series) => series.name)).toEqual(['gold · gmv', 'gold · n', 'silver · gmv', 'silver · n']);
  });

  it('puts a time series in ascending order, keeps gaps, and carries the truncation flag', () => {
    const time = result(
      [col('month', 'time_dimension', 'date'), col('gmv', 'metric', 'decimal')],
      [
        { month: '2026-03-01', gmv: '30' },
        { month: '2026-01-01', gmv: '10' },
        { month: '2026-02-01', gmv: null },
      ],
      { is_truncated: true },
    );
    expect(buildChartModel(time, 'line')).toEqual({
      kind: 'line',
      labels: ['2026-01-01', '2026-02-01', '2026-03-01'],
      series: [{ name: 'gmv', values: [10, null, 30] }],
      isTime: true,
      truncated: true,
    });
  });

  it('renders nothing for a pie when the model is not single-series', () => {
    expect(buildChartModel(null, 'pie')).toBeNull();
  });
});

describe('chart option', () => {
  const model = buildChartModel(REGION_REVENUE, 'bar')!;

  it('formats axis labels compactly', () => {
    expect(formatCompact(2500)).toBe('2.5k');
    expect(formatCompact(1_234_567)).toBe('1.2M');
    expect(formatCompact(2_000_000_000)).toBe('2B');
    expect(formatCompact(12.34)).toBe('12.34');
    expect(formatCompact(0)).toBe('0');
    expect(formatCompact(-500)).toBe('-500');
  });

  it('hides series that would be invisible next to the largest one', () => {
    expect(initiallyHidden(model)).toEqual(['order_count']);
    const comparable = buildChartModel(
      result(
        [col('region', 'dimension'), col('a', 'metric', 'decimal'), col('b', 'metric', 'decimal')],
        [{ region: 'NA', a: 100, b: 5 }],
      ),
      'bar',
    )!;
    expect(initiallyHidden(comparable)).toEqual([]);
  });

  it('builds a bar option with the inferred data, themed colors, and a toolbox for PNG and a data table', () => {
    const option = buildChartOption(model, palette, text) as Record<string, any>;
    expect(option.color).toEqual(palette.series);
    expect(option.textStyle).toEqual({ fontFamily: 'sans-serif' });
    expect(option.tooltip.trigger).toBe('axis');
    expect(option.legend.selected).toEqual({ order_count: false });
    expect(option.xAxis.data).toEqual(['NA', 'APAC', 'EMEA']);
    expect(option.series.map((series: { type: string; name: string; data: unknown[] }) => [series.type, series.name, series.data])).toEqual([
      ['bar', 'total_revenue', [2500, 2000.5, 450.25]],
      ['bar', 'order_count', [1, 2, 1]],
    ]);
    const toolbox = option.toolbox.feature;
    expect(toolbox.saveAsImage).toMatchObject({ name: 'chart', title: 'Save as image', backgroundColor: '#ffffff' });
    expect(toolbox.dataView).toMatchObject({ title: 'Data view', lang: ['Data view', 'Close', 'Refresh'], readOnly: true });
  });

  it('builds a line option for a time series and a pie option from a single series', () => {
    const line = buildChartOption(
      buildChartModel(
        result([col('month', 'time_dimension', 'date'), col('gmv', 'metric', 'decimal')], [{ month: '2026-01-01', gmv: 1 }, { month: '2026-02-01', gmv: 2 }]),
        'line',
      )!,
      palette,
      text,
    ) as Record<string, any>;
    expect(line.xAxis.boundaryGap).toBe(false);
    expect(line.series[0].type).toBe('line');
    expect(line.series[0].areaStyle).toBeDefined();

    const pie = buildChartOption(
      buildChartModel(result([col('region', 'dimension'), col('gmv', 'metric', 'decimal')], [{ region: 'NA', gmv: 3 }, { region: 'APAC', gmv: 1 }]), 'pie')!,
      palette,
      text,
    ) as Record<string, any>;
    expect(pie.tooltip.trigger).toBe('item');
    expect(pie.series[0].type).toBe('pie');
    expect(pie.series[0].data).toEqual([
      { name: 'NA', value: 3 },
      { name: 'APAC', value: 1 },
    ]);
    expect(pie.xAxis).toBeUndefined();
  });

  it('escapes warehouse text in the data view table', () => {
    const hostile = buildChartModel(
      result([col('region', 'dimension'), col('gmv', 'metric', 'decimal')], [{ region: '<script>alert(1)</script>', gmv: 1234.5 }]),
      'bar',
    )!;
    const option = buildChartOption(hostile, palette, text) as Record<string, any>;
    const html: string = option.toolbox.feature.dataView.optionToContent();
    expect(html).toContain('&lt;script&gt;alert(1)&lt;/script&gt;');
    expect(html).not.toContain('<script');
    // Values are shown with the reader's number formatting.
    expect(html).toContain('1,234.5');
  });
});

// The canvas itself needs a real browser; the block is verified against a recorded chart instead.
const echarts = vi.hoisted(() => {
  const chart = { setOption: vi.fn(), resize: vi.fn(), dispose: vi.fn() };
  return { chart, init: vi.fn((_container: Element) => chart), use: vi.fn() };
});

vi.mock('echarts/core', () => echarts);

describe('EChartsBlock', () => {
  it('initializes once per mount, applies each new option in full, and disposes on unmount', async () => {
    const { default: EChartsBlock } = await import('../components/agent/EChartsBlock');
    const first = { series: [{ type: 'bar', data: [1] }] };
    const second = { series: [{ type: 'pie', data: [1] }] };
    const { container, rerender, unmount } = render(<EChartsBlock option={first} ariaLabel="Result chart" />);

    const canvas = container.querySelector('[data-testid="agent-chart-canvas"]');
    expect(canvas).toHaveAttribute('role', 'img');
    expect(canvas).toHaveAttribute('aria-label', 'Result chart');
    expect(echarts.init).toHaveBeenCalledTimes(1);
    expect(echarts.init.mock.calls[0][0]).toBe(canvas);
    expect(echarts.chart.setOption).toHaveBeenCalledWith(first, { notMerge: true });

    rerender(<EChartsBlock option={second} ariaLabel="Result chart" />);
    expect(echarts.chart.setOption).toHaveBeenLastCalledWith(second, { notMerge: true });
    expect(echarts.init).toHaveBeenCalledTimes(1);

    unmount();
    expect(echarts.chart.dispose).toHaveBeenCalledTimes(1);
  });
});
