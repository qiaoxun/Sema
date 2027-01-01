export type ChartKind = 'bar' | 'line' | 'pie';

/** The slice of an execution result a chart is built from; both governed and exploratory results fit. */
export interface ChartableResult {
  columns: ReadonlyArray<{ name: string; role: string; type: string }>;
  rows: ReadonlyArray<Record<string, unknown>>;
  is_truncated: boolean;
  dry_run: boolean;
}

export interface ChartSeries {
  /** The metric name, or `group · metric` when the rows are split by a second dimension. */
  name: string;
  values: Array<number | null>;
}

/** Everything a chart needs, derived only from the executed result — never from the model's prose. */
export interface ChartModel {
  kind: ChartKind;
  /** One label per data point along the category (or time) axis. */
  labels: string[];
  series: ChartSeries[];
  /** The x-axis is a time dimension and the points are in ascending time order. */
  isTime: boolean;
  truncated: boolean;
}

export interface ChartCapabilities {
  /** The kinds this result can be drawn as; the first one is the default. */
  kinds: ChartKind[];
}

/** Beyond these a chart stops being readable; the table in Details remains. */
const MAX_CATEGORIES = 50;
const MAX_LINE_POINTS = 500;
const MAX_PIE_SLICES = 8;
const MAX_GROUPS = 10;
const MAX_ROWS = 5000;

const NUMERIC_TYPES = new Set([
  'integer',
  'int',
  'int2',
  'int4',
  'int8',
  'smallint',
  'bigint',
  'decimal',
  'numeric',
  'real',
  'float',
  'float4',
  'float8',
  'double',
  'money',
  'number',
]);

interface ChartColumn {
  name: string;
  role: string;
  type: string;
}

interface ResultShape {
  measures: ChartColumn[];
  /** Columns whose values form one x-axis label (the group column, if any, is left out). */
  xColumns: ChartColumn[];
  /** The single extra dimension whose values split the rows into series. */
  groupColumn: ChartColumn | null;
  groupLabels: string[];
  /** Rows in display order: as returned, or ascending by time when the x-axis is a time dimension. */
  rows: ReadonlyArray<Record<string, unknown>>;
  xLabels: string[];
  isTime: boolean;
  truncated: boolean;
}

/** A chart value: numbers and numeric strings from the warehouse, null for anything else. */
export function toChartNumber(value: unknown): number | null {
  if (typeof value === 'number') return Number.isFinite(value) ? value : null;
  if (typeof value === 'bigint') return Number(value);
  if (typeof value !== 'string') return null;
  const text = value.trim().replace(/,/g, '');
  if (!text) return null;
  const parsed = Number(text);
  return Number.isFinite(parsed) ? parsed : null;
}

function toLabel(value: unknown): string {
  if (value === null || value === undefined) return '—';
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}

function isNumericType(type: string): boolean {
  const normalized = type.trim().toLowerCase();
  return (
    NUMERIC_TYPES.has(normalized) ||
    normalized === 'double precision' ||
    /^(decimal|numeric)\(/.test(normalized)
  );
}

/** Metric and aggregation columns; an unrecognized type falls back to inspecting the values. */
function measureColumns(columns: ReadonlyArray<ChartColumn>, rows: ReadonlyArray<Record<string, unknown>>) {
  return columns.filter((column) => {
    if (column.role !== 'metric' && column.role !== 'aggregation') return false;
    return isNumericType(column.type) || rows.some((row) => toChartNumber(row[column.name]) !== null);
  });
}

function rowLabel(row: Record<string, unknown>, columns: ReadonlyArray<ChartColumn>): string {
  return columns.map((column) => toLabel(row[column.name])).join(' / ');
}

/** Labels in order of first appearance, which is the query's own ORDER BY. */
function distinctLabels(rows: ReadonlyArray<Record<string, unknown>>, columns: ReadonlyArray<ChartColumn>): string[] {
  const seen = new Set<string>();
  const labels: string[] = [];
  for (const row of rows) {
    const label = rowLabel(row, columns);
    if (!seen.has(label)) {
      seen.add(label);
      labels.push(label);
    }
  }
  return labels;
}

/** Ascending by time; mixed or exotic values keep the order the query returned. */
function sortByTime(rows: ReadonlyArray<Record<string, unknown>>, column: string) {
  return [...rows].sort((a, b) => {
    const left = a[column];
    const right = b[column];
    if (typeof left === 'number' && typeof right === 'number') return left - right;
    if (typeof left === 'string' && typeof right === 'string') return left < right ? -1 : left > right ? 1 : 0;
    return 0;
  });
}

function shapeOf(result: ChartableResult | null | undefined): ResultShape | null {
  if (!result || result.dry_run) return null;
  const source = result.rows;
  if (source.length === 0 || source.length > MAX_ROWS) return null;
  const measures = measureColumns(result.columns, source);
  if (measures.length === 0) return null;

  const timeColumn = result.columns.find((column) => column.role === 'time_dimension') ?? null;
  const categoryColumns = result.columns.filter((column) => column.role === 'dimension');
  const xColumn = timeColumn ?? categoryColumns[0];
  if (!xColumn) return null;

  const extraDimensions = categoryColumns.filter((column) => column !== xColumn);
  const rows = timeColumn ? sortByTime(source, timeColumn.name) : source;
  // Exactly one extra dimension with a handful of values becomes the legend; anything more is folded into the label.
  const candidate = extraDimensions.length === 1 ? distinctLabels(rows, extraDimensions) : [];
  const groupColumn =
    candidate.length >= 2 && candidate.length <= MAX_GROUPS ? extraDimensions[0] : null;
  const xColumns = groupColumn ? [xColumn] : [xColumn, ...extraDimensions];

  return {
    measures,
    xColumns,
    groupColumn,
    groupLabels: groupColumn ? candidate : [],
    rows,
    xLabels: distinctLabels(rows, xColumns),
    isTime: timeColumn !== null,
    truncated: result.is_truncated,
  };
}

/** Which chart kinds a result supports, or null when it is not chartable at all. */
export function chartCapabilities(result: ChartableResult | null | undefined): ChartCapabilities | null {
  const shape = shapeOf(result);
  if (!shape) return null;
  if (shape.isTime) {
    if (shape.xLabels.length > MAX_LINE_POINTS) return null;
    return { kinds: shape.xLabels.length <= MAX_CATEGORIES ? ['line', 'bar'] : ['line'] };
  }
  if (shape.xLabels.length > MAX_CATEGORIES) return null;
  const kinds: ChartKind[] = ['bar'];
  const singleMetric = shape.measures.length === 1 && !shape.groupColumn;
  const nonNegative = shape.rows.every((row) => {
    const value = toChartNumber(row[shape.measures[0].name]);
    return value === null || value >= 0;
  });
  if (singleMetric && shape.xLabels.length <= MAX_PIE_SLICES && nonNegative) kinds.push('pie');
  return { kinds };
}

/** The data for one chart kind, or null when the result cannot be drawn that way. */
export function buildChartModel(result: ChartableResult | null | undefined, kind: ChartKind): ChartModel | null {
  const shape = shapeOf(result);
  if (!shape) return null;
  const valuesFor = (measure: ChartColumn, group: string | null): Array<number | null> => {
    const groupColumn = group === null ? null : shape.groupColumn;
    const byLabel = new Map<string, number | null>();
    for (const row of shape.rows) {
      if (groupColumn && toLabel(row[groupColumn.name]) !== group) continue;
      byLabel.set(rowLabel(row, shape.xColumns), toChartNumber(row[measure.name]));
    }
    return shape.xLabels.map((label) => byLabel.get(label) ?? null);
  };
  const truncated = shape.truncated;
  if (kind === 'pie') {
    if (shape.measures.length !== 1 || shape.groupColumn) return null;
    return {
      kind,
      labels: shape.xLabels,
      series: [{ name: shape.measures[0].name, values: valuesFor(shape.measures[0], null) }],
      isTime: shape.isTime,
      truncated,
    };
  }
  const series =
    shape.groupColumn === null
      ? shape.measures.map((measure) => ({ name: measure.name, values: valuesFor(measure, null) }))
      : shape.groupLabels.flatMap((group) =>
          shape.measures.map((measure) => ({
            name: shape.measures.length === 1 ? group : `${group} · ${measure.name}`,
            values: valuesFor(measure, group),
          })),
        );
  return { kind, labels: shape.xLabels, series, isTime: shape.isTime, truncated };
}
