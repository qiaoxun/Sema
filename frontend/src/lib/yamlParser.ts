import yaml from 'js-yaml';
import type { CrawledColumnSpec, StoredTableSnapshot } from './api';

export type FieldDataType =
  | 'date'
  | 'datetime'
  | 'timestamptz'
  | 'string'
  | 'integer'
  | 'decimal'
  | 'boolean';

export interface ParsedDimension {
  name: string;
  column: string;
  type: string;
  description: string | null;
  hidden: boolean;
  allowLiveLookup: boolean;
  sensitivity: string | null;
  isPartition: boolean;
}

export interface ParsedMeasure {
  name: string;
  column: string;
  type: string;
  description: string | null;
  allowExploratory: boolean;
  nonAdditive: boolean;
}

export interface ParsedMandatoryFilter {
  name: string;
  field: string;
  operator: string;
  value: unknown;
}

export interface ParsedEntityExploratoryPolicy {
  enabled: boolean;
  mandatoryFilters: ParsedMandatoryFilter[];
}

export interface ParsedDomainExploratoryPolicy {
  enabled: boolean;
  allowedRoles: string[];
  maxRangeDays: number | null;
  maxAggregations: number | null;
  maxDimensions: number | null;
  maxFilters: number | null;
  maxAggregationFilters: number | null;
  maxHaving: number | null;
  maxJoinDepth: number | null;
  maxLimit: number | null;
}

export interface ParsedRelationship {
  name: string;
  sourceEntity: string;
  targetEntity: string;
  cardinality: string;
  joinOn: string;
  joinType: string;
  isDefault: boolean;
  description: string | null;
}

export interface ParsedEntity {
  name: string;
  displayName: string | null;
  description: string | null;
  primaryKey: string;
  defaultTimeDimension: string | null;
  physicalTable: string | null;
  virtualView: string | null;
  partitionColumn: string | null;
  partitionDimension: string | null;
  partitionFormat: string | null;
  caveats: string[];
  exploratory: ParsedEntityExploratoryPolicy;
  dimensions: ParsedDimension[];
  measures: ParsedMeasure[];
  relationships: ParsedRelationship[];
  metricCount: number;
  sourceFile?: string;
}

export interface ParsedMetric {
  name: string;
  displayName: string | null;
  type: string;
  entity: string | null;
  expression: string | null;
  baseMetric: string | null;
  baseExpression: string | null;
  filters: string[];
  nonAdditive: boolean;
  unit: string | null;
  description: string | null;
  sourceFile?: string;
}

export interface ParsedGlossaryEntry {
  term: string;
  synonyms: string[];
  mappedMetrics: string[];
  definition: string | null;
  sourceFile?: string;
}

export interface ParsedVerifiedQuery {
  id: string;
  question: string;
  dsl: Record<string, unknown>;
}

export interface ParsedDomainPreview {
  domain: string;
  datasource: string;
  displayName: string | null;
  timezone: string;
  exploratory: ParsedDomainExploratoryPolicy;
  entities: ParsedEntity[];
  metrics: ParsedMetric[];
  relationships: ParsedRelationship[];
  glossary: ParsedGlossaryEntry[];
  verifiedQueries: ParsedVerifiedQuery[];
  parseError: string | null;
}

export interface ScaffoldEntityOptions {
  domain: string;
  datasourceName: string;
  snapshot: StoredTableSnapshot;
  entityName: string;
  displayName?: string | null;
}

const EMPTY_PREVIEW: ParsedDomainPreview = {
  domain: '',
  datasource: '',
  displayName: null,
  timezone: 'UTC',
  exploratory: { enabled: false, allowedRoles: [], maxRangeDays: null, maxAggregations: null, maxDimensions: null, maxFilters: null, maxAggregationFilters: null, maxHaving: null, maxJoinDepth: null, maxLimit: null },
  entities: [],
  metrics: [],
  relationships: [],
  glossary: [],
  verifiedQueries: [],
  parseError: null,
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function asString(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null;
}

function asStringArray(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value
    .map((item) => (typeof item === 'string' ? item.trim() : String(item ?? '').trim()))
    .filter(Boolean);
}

function asPositiveInt(value: unknown): number | null {
  return typeof value === 'number' && Number.isInteger(value) && value > 0 ? value : null;
}

function parseDomainExploratoryPolicy(value: unknown): ParsedDomainExploratoryPolicy {
  const raw = isRecord(value) ? value : {};
  return {
    enabled: Boolean(raw.enabled), allowedRoles: asStringArray(raw.allowed_roles),
    maxRangeDays: asPositiveInt(raw.max_range_days), maxAggregations: asPositiveInt(raw.max_aggregations),
    maxDimensions: asPositiveInt(raw.max_dimensions), maxFilters: asPositiveInt(raw.max_filters),
    maxAggregationFilters: asPositiveInt(raw.max_aggregation_filters), maxHaving: asPositiveInt(raw.max_having),
    maxJoinDepth: asPositiveInt(raw.max_join_depth), maxLimit: asPositiveInt(raw.max_limit),
  };
}

function parseEntityExploratoryPolicy(value: unknown): ParsedEntityExploratoryPolicy {
  const raw = isRecord(value) ? value : {};
  const mandatoryFilters = Array.isArray(raw.mandatory_filters) ? raw.mandatory_filters.flatMap((item) => {
    if (!isRecord(item)) return [];
    const name = asString(item.name);
    const field = asString(item.field);
    const operator = asString(item.operator);
    return name && field && operator ? [{ name, field, operator, value: item.value }] : [];
  }) : [];
  return { enabled: Boolean(raw.enabled), mandatoryFilters };
}

export function normalizeBundlePath(rawPath: string): string {
  let cleaned = rawPath.trim().replace(/\\/g, '/');
  while (cleaned.startsWith('./')) {
    cleaned = cleaned.slice(2);
  }
  cleaned = cleaned.replace(/^\/+/, '');
  return cleaned;
}

function parseSingleYamlMapping(
  filePath: string,
  content: string,
): Record<string, unknown> {
  if (!content.trim()) {
    return {};
  }
  let parsed: unknown;
  try {
    parsed = yaml.load(content);
  } catch (err) {
    if (err instanceof yaml.YAMLException) {
      const line = err.mark?.line !== undefined ? err.mark.line + 1 : 1;
      throw new Error(`${filePath}:${line}: ${err.reason || err.message}`);
    }
    throw err;
  }

  if (parsed === null || parsed === undefined) {
    return {};
  }
  if (!isRecord(parsed)) {
    throw new Error(`${filePath}:1: Top-level YAML document must be a mapping.`);
  }
  return parsed;
}

function mergeSectionArray(
  target: Record<string, unknown>,
  part: Record<string, unknown>,
  section: string,
  filePath: string,
  sourceMap?: Map<unknown, string>,
): void {
  const items = part[section];
  if (items === undefined || items === null) {
    return;
  }
  if (!Array.isArray(items)) {
    throw new Error(`${filePath}: Section '${section}' must be a list.`);
  }
  if (sourceMap) {
    for (const item of items) {
      if (isRecord(item)) {
        sourceMap.set(item, filePath);
      }
    }
  }
  const existing = target[section];
  if (existing === undefined || existing === null) {
    target[section] = [...items];
    return;
  }
  if (!Array.isArray(existing)) {
    throw new Error(`domain.yaml: Section '${section}' must be a list.`);
  }
  existing.push(...items);
}

interface MergedBundleResult {
  merged: Record<string, unknown>;
  sourceMap: Map<unknown, string>;
}

function mergeYamlBundleFiles(files: Record<string, string>): MergedBundleResult {
  const normalized: Record<string, string> = {};
  for (const [rawPath, content] of Object.entries(files)) {
    const cleanPath = normalizeBundlePath(rawPath);
    if (cleanPath) {
      normalized[cleanPath] = content;
    }
  }

  const sourceMap = new Map<unknown, string>();
  const keys = Object.keys(normalized);
  if (keys.length === 0) {
    return { merged: {}, sourceMap };
  }

  if (keys.length === 1 && !('domain.yaml' in normalized)) {
    const onlyKey = keys[0];
    const parsed = parseSingleYamlMapping(onlyKey, normalized[onlyKey]);
    for (const sec of ['entities', 'metrics', 'glossary', 'verified_queries']) {
      if (Array.isArray(parsed[sec])) {
        for (const item of parsed[sec] as unknown[]) {
          if (isRecord(item)) sourceMap.set(item, onlyKey);
        }
      }
    }
    return { merged: parsed, sourceMap };
  }

  if (!('domain.yaml' in normalized)) {
    throw new Error('Missing required domain.yaml in multi-file bundle.');
  }

  const merged: Record<string, unknown> = {
    ...parseSingleYamlMapping('domain.yaml', normalized['domain.yaml']),
  };
  for (const sec of ['entities', 'metrics', 'glossary', 'verified_queries']) {
    if (Array.isArray(merged[sec])) {
      for (const item of merged[sec] as unknown[]) {
        if (isRecord(item)) sourceMap.set(item, 'domain.yaml');
      }
    }
  }

  const mergeDirs: Array<[string, string]> = [
    ['entities', 'entities'],
    ['metrics', 'metrics'],
  ];

  for (const [dirName, section] of mergeDirs) {
    const prefix = `${dirName}/`;
    const partPaths = keys
      .filter(
        (path) =>
          path.startsWith(prefix) &&
          !path.slice(prefix.length).includes('/') &&
          path.endsWith('.yaml'),
      )
      .sort();

    for (const partPath of partPaths) {
      const partData = parseSingleYamlMapping(partPath, normalized[partPath]);
      mergeSectionArray(merged, partData, section, partPath, sourceMap);
    }
  }

  const mergeFiles: Array<[string, string]> = [
    ['glossary.yaml', 'glossary'],
    ['verified_queries.yaml', 'verified_queries'],
  ];

  for (const [fileName, section] of mergeFiles) {
    if (!(fileName in normalized)) continue;
    const partData = parseSingleYamlMapping(fileName, normalized[fileName]);
    mergeSectionArray(merged, partData, section, fileName, sourceMap);
  }

  return { merged, sourceMap };
}

export function parseDomainBundleYaml(files: Record<string, string>): ParsedDomainPreview {
  let merged: Record<string, unknown>;
  let sourceMap: Map<unknown, string>;
  try {
    const result = mergeYamlBundleFiles(files);
    merged = result.merged;
    sourceMap = result.sourceMap;
  } catch (err) {
    return {
      ...EMPTY_PREVIEW,
      parseError: err instanceof Error ? err.message : String(err),
    };
  }

  const metrics: ParsedMetric[] = [];
  if (Array.isArray(merged.metrics)) {
    for (const rawMetric of merged.metrics) {
      if (!isRecord(rawMetric)) continue;
      const name = asString(rawMetric.name);
      if (!name) continue;
      metrics.push({
        name,
        displayName: asString(rawMetric.display_name),
        type: asString(rawMetric.type) ?? 'atomic',
        entity: asString(rawMetric.entity),
        expression: asString(rawMetric.expression),
        baseMetric: asString(rawMetric.base_metric),
        baseExpression: asString(rawMetric.base_expression),
        filters: asStringArray(rawMetric.filters),
        nonAdditive: Boolean(rawMetric.non_additive),
        unit: asString(rawMetric.unit),
        description: asString(rawMetric.description),
        sourceFile: sourceMap.get(rawMetric),
      });
    }
  }

  const metricCountByEntity = new Map<string, number>();
  for (const metric of metrics) {
    if (metric.entity) {
      metricCountByEntity.set(metric.entity, (metricCountByEntity.get(metric.entity) ?? 0) + 1);
    }
  }

  const entities: ParsedEntity[] = [];
  const allRelationships: ParsedRelationship[] = [];

  if (Array.isArray(merged.entities)) {
    for (const rawEntity of merged.entities) {
      if (!isRecord(rawEntity)) continue;
      const entityName = asString(rawEntity.name);
      if (!entityName) continue;

      const physicalSource = isRecord(rawEntity.physical_source)
        ? rawEntity.physical_source
        : null;
      const partition = physicalSource && isRecord(physicalSource.partition)
        ? physicalSource.partition
        : null;

      const partitionColumn = partition ? asString(partition.column) : null;
      const partitionDimension = partition ? asString(partition.dimension) : null;
      const partitionFormat = partition ? asString(partition.physical_format) : null;

      const dimensions: ParsedDimension[] = [];
      if (Array.isArray(rawEntity.dimensions)) {
        for (const rawDim of rawEntity.dimensions) {
          if (!isRecord(rawDim)) continue;
          const dimName = asString(rawDim.name);
          if (!dimName) continue;
          const dimColumn = asString(rawDim.column) ?? dimName;
          const isPartition = Boolean(
            (partitionDimension && dimName === partitionDimension) ||
              (partitionColumn && dimColumn === partitionColumn),
          );
          dimensions.push({
            name: dimName,
            column: dimColumn,
            type: asString(rawDim.type) ?? 'string',
            description: asString(rawDim.description),
            hidden: Boolean(rawDim.hidden),
            allowLiveLookup: Boolean(rawDim.allow_live_lookup),
            sensitivity: asString(rawDim.sensitivity),
            isPartition,
          });
        }
      }

      const measures: ParsedMeasure[] = [];
      if (Array.isArray(rawEntity.measures)) {
        for (const rawMeasure of rawEntity.measures) {
          if (!isRecord(rawMeasure)) continue;
          const measName = asString(rawMeasure.name);
          if (!measName) continue;
          measures.push({
            name: measName,
            column: asString(rawMeasure.column) ?? measName,
            type: asString(rawMeasure.type) ?? 'decimal',
            description: asString(rawMeasure.description),
            allowExploratory: Boolean(rawMeasure.allow_exploratory),
            nonAdditive: Boolean(rawMeasure.non_additive),
          });
        }
      }

      const relationships: ParsedRelationship[] = [];
      if (Array.isArray(rawEntity.relationships)) {
        for (const rawRel of rawEntity.relationships) {
          if (!isRecord(rawRel)) continue;
          const relName = asString(rawRel.name);
          const targetEntity = asString(rawRel.target_entity);
          if (!relName || !targetEntity) continue;
          const rel: ParsedRelationship = {
            name: relName,
            sourceEntity: entityName,
            targetEntity,
            cardinality: asString(rawRel.cardinality) ?? 'many_to_one',
            joinOn: asString(rawRel.join_on) ?? '',
            joinType: asString(rawRel.join_type) ?? 'left',
            isDefault: Boolean(rawRel.is_default),
            description: asString(rawRel.description),
          };
          relationships.push(rel);
          allRelationships.push(rel);
        }
      }

      entities.push({
        name: entityName,
        displayName: asString(rawEntity.display_name),
        description: asString(rawEntity.description),
        primaryKey: asString(rawEntity.primary_key) ?? '',
        defaultTimeDimension: asString(rawEntity.default_time_dimension),
        physicalTable: physicalSource ? asString(physicalSource.table) : null,
        virtualView: physicalSource ? asString(physicalSource.virtual_view) : null,
        partitionColumn,
        partitionDimension,
        partitionFormat,
        caveats: asStringArray(rawEntity.caveats),
        exploratory: parseEntityExploratoryPolicy(rawEntity.exploratory),
        dimensions,
        measures,
        relationships,
        metricCount: metricCountByEntity.get(entityName) ?? 0,
        sourceFile: sourceMap.get(rawEntity),
      });
    }
  }

  const glossary: ParsedGlossaryEntry[] = [];
  if (Array.isArray(merged.glossary)) {
    for (const rawEntry of merged.glossary) {
      if (!isRecord(rawEntry)) continue;
      const term = asString(rawEntry.term);
      if (!term) continue;
      glossary.push({
        term,
        synonyms: asStringArray(rawEntry.synonyms),
        mappedMetrics: asStringArray(rawEntry.mapped_metrics),
        definition: asString(rawEntry.definition),
        sourceFile: sourceMap.get(rawEntry),
      });
    }
  }

  const verifiedQueries: ParsedVerifiedQuery[] = [];
  if (Array.isArray(merged.verified_queries)) {
    for (const rawQuery of merged.verified_queries) {
      if (!isRecord(rawQuery)) continue;
      const id = asString(rawQuery.id);
      const question = asString(rawQuery.question);
      if (!id || !question) continue;
      verifiedQueries.push({
        id,
        question,
        dsl: isRecord(rawQuery.dsl) ? rawQuery.dsl : {},
      });
    }
  }

  return {
    domain: asString(merged.domain) ?? '',
    datasource: asString(merged.datasource) ?? '',
    displayName: asString(merged.display_name),
    timezone: asString(merged.timezone) ?? 'UTC',
    exploratory: parseDomainExploratoryPolicy(merged.exploratory_queries),
    entities,
    metrics,
    relationships: allRelationships,
    glossary,
    verifiedQueries,
    parseError: null,
  };
}

export function mapSqlTypeToSemanticType(sqlType: string): FieldDataType {
  const normalized = sqlType.trim().toLowerCase();
  if (normalized.includes('timestamptz') || normalized.includes('with time zone')) {
    return 'timestamptz';
  }
  if (normalized.includes('timestamp') || normalized.includes('datetime')) {
    return 'datetime';
  }
  if (normalized === 'date' || normalized.startsWith('date(')) {
    return 'date';
  }
  if (normalized.includes('bool')) {
    return 'boolean';
  }
  if (
    normalized.includes('bigint') ||
    normalized.includes('smallint') ||
    normalized.includes('tinyint') ||
    normalized.includes('int') ||
    normalized.includes('serial')
  ) {
    return 'integer';
  }
  if (
    normalized.includes('numeric') ||
    normalized.includes('decimal') ||
    normalized.includes('float') ||
    normalized.includes('double') ||
    normalized.includes('real') ||
    normalized.includes('money')
  ) {
    return 'decimal';
  }
  return 'string';
}

function isTimeType(fieldType: FieldDataType): boolean {
  return fieldType === 'date' || fieldType === 'datetime' || fieldType === 'timestamptz';
}

function isNumericType(fieldType: FieldDataType): boolean {
  return fieldType === 'integer' || fieldType === 'decimal';
}

function partitionFormatForType(fieldType: FieldDataType): string {
  switch (fieldType) {
    case 'timestamptz':
      return 'timestamptz';
    case 'datetime':
      return 'datetime';
    case 'integer':
      return 'int_yyyymmdd';
    case 'string':
      return 'string_yyyy_mm_dd';
    default:
      return 'date';
  }
}

function toDisplayLabel(identifier: string): string {
  return identifier
    .split(/[_\s-]+/)
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(' ');
}

function extractPartitionColumn(snapshot: StoredTableSnapshot): string | null {
  const info = snapshot.partition_info;
  if (!info || !isRecord(info)) return null;
  const cols = info.columns;
  if (!Array.isArray(cols) || cols.length === 0) return null;
  const first = cols[0];
  return typeof first === 'string' && first.trim() ? first.trim() : null;
}

export function scaffoldEntityYaml({
  domain,
  datasourceName,
  snapshot,
  entityName,
  displayName,
}: ScaffoldEntityOptions): string {
  const cols: CrawledColumnSpec[] = snapshot.columns_json;
  const pkCol = cols.find((c) => c.is_pk) ?? cols[0];
  const primaryKey = pkCol ? pkCol.name : 'id';
  const partitionCol = extractPartitionColumn(snapshot);

  const typedCols = cols.map((col) => ({
    col,
    semanticType: mapSqlTypeToSemanticType(col.type),
  }));

  const partitionColEntry = partitionCol
    ? typedCols.find((item) => item.col.name === partitionCol)
    : undefined;
  const firstTimeEntry = typedCols.find((item) => isTimeType(item.semanticType));

  const defaultTimeDimension =
    partitionColEntry && isTimeType(partitionColEntry.semanticType)
      ? partitionColEntry.col.name
      : firstTimeEntry
        ? firstTimeEntry.col.name
        : partitionColEntry
          ? partitionColEntry.col.name
          : undefined;

  const dimensions: Array<Record<string, unknown>> = [];
  const measures: Array<Record<string, unknown>> = [];

  for (const { col, semanticType } of typedCols) {
    const isPk = col.name === primaryKey || col.is_pk;
    const isPart = Boolean(partitionCol && col.name === partitionCol);
    const isForeignId = /^id$|_id$/i.test(col.name);

    if (isNumericType(semanticType) && !isPk && !isPart && !isForeignId) {
      const measObj: Record<string, unknown> = {
        name: col.name,
        column: col.name,
        type: semanticType,
      };
      if (col.comment) {
        measObj.description = col.comment;
      }
      measures.push(measObj);
      continue;
    }

    const dimObj: Record<string, unknown> = {
      name: col.name,
      column: col.name,
      type: semanticType,
    };
    if (col.comment) {
      dimObj.description = col.comment;
    }
    dimensions.push(dimObj);
  }

  if (dimensions.length === 0 && primaryKey) {
    dimensions.push({
      name: primaryKey,
      column: primaryKey,
      type: 'string',
    });
  }

  const physicalTable = snapshot.schema_name
    ? `${snapshot.schema_name}.${snapshot.table_name}`
    : snapshot.table_name;

  const physicalSource: Record<string, unknown> = {
    table: physicalTable,
  };
  if (partitionCol) {
    physicalSource.partition = {
      column: partitionCol,
      dimension: partitionCol,
      physical_format: partitionColEntry
        ? partitionFormatForType(partitionColEntry.semanticType)
        : 'date',
      require_filter: true,
      max_range_days: 366,
    };
  }

  const entityDef: Record<string, unknown> = {
    name: entityName,
    display_name: toDisplayLabel(entityName),
  };
  if (snapshot.table_comment) {
    entityDef.description = snapshot.table_comment;
  }
  entityDef.physical_source = physicalSource;
  entityDef.primary_key = primaryKey;
  if (defaultTimeDimension) {
    entityDef.default_time_dimension = defaultTimeDimension;
  }
  entityDef.dimensions = dimensions;
  if (measures.length > 0) {
    entityDef.measures = measures;
  }

  const metrics: Array<Record<string, unknown>> = [
    {
      name: `${entityName}_count`,
      display_name: `${toDisplayLabel(entityName)} Count`,
      type: 'atomic',
      entity: entityName,
      expression: `COUNT(${primaryKey})`,
    },
  ];

  if (measures.length > 0) {
    const primaryMeasure = measures[0];
    const measureName = String(primaryMeasure.name);
    const measureCol = String(primaryMeasure.column);
    metrics.push({
      name: `total_${measureName}`,
      display_name: `Total ${toDisplayLabel(measureName)}`,
      type: 'atomic',
      entity: entityName,
      expression: `SUM(${measureCol})`,
    });
  }

  const bundle: Record<string, unknown> = {
    version: '1.0',
    domain,
    display_name: displayName ?? toDisplayLabel(domain),
    datasource: datasourceName,
    timezone: 'UTC',
    entities: [entityDef],
    metrics,
  };

  return yaml.dump(bundle, {
    noRefs: true,
    lineWidth: 120,
    sortKeys: false,
  });
}

export function mergeScaffoldedYamlIntoFile(
  existingYaml: string,
  scaffoldedYaml: string,
  targetFilePath: string,
): string {
  const incoming = parseSingleYamlMapping('scaffold.yaml', scaffoldedYaml);
  const existing = existingYaml.trim()
    ? parseSingleYamlMapping(targetFilePath, existingYaml)
    : {};

  const isEntitiesSubfile = targetFilePath.startsWith('entities/');
  const isMetricsSubfile = targetFilePath.startsWith('metrics/');

  if (isEntitiesSubfile) {
    const mergedEntities = Array.isArray(existing.entities) ? [...existing.entities] : [];
    if (Array.isArray(incoming.entities)) {
      mergedEntities.push(...incoming.entities);
    }
    return yaml.dump({ entities: mergedEntities }, { noRefs: true, lineWidth: 120, sortKeys: false });
  }

  if (isMetricsSubfile) {
    const mergedMetrics = Array.isArray(existing.metrics) ? [...existing.metrics] : [];
    if (Array.isArray(incoming.metrics)) {
      mergedMetrics.push(...incoming.metrics);
    }
    return yaml.dump({ metrics: mergedMetrics }, { noRefs: true, lineWidth: 120, sortKeys: false });
  }

  const merged: Record<string, unknown> = {
    version: existing.version ?? incoming.version ?? '1.0',
    domain: existing.domain ?? incoming.domain,
    display_name: existing.display_name ?? incoming.display_name,
    datasource: existing.datasource ?? incoming.datasource,
    timezone: existing.timezone ?? incoming.timezone ?? 'UTC',
    ...existing,
  };

  const existingEntities = Array.isArray(existing.entities) ? [...existing.entities] : [];
  if (Array.isArray(incoming.entities)) {
    for (const ent of incoming.entities) {
      if (!isRecord(ent)) continue;
      const entName = asString(ent.name);
      const dupIdx = existingEntities.findIndex(
        (item) => isRecord(item) && asString(item.name) === entName,
      );
      if (dupIdx >= 0) {
        existingEntities[dupIdx] = ent;
      } else {
        existingEntities.push(ent);
      }
    }
  }
  merged.entities = existingEntities;

  const existingMetrics = Array.isArray(existing.metrics) ? [...existing.metrics] : [];
  if (Array.isArray(incoming.metrics)) {
    for (const met of incoming.metrics) {
      if (!isRecord(met)) continue;
      const metName = asString(met.name);
      const dupIdx = existingMetrics.findIndex(
        (item) => isRecord(item) && asString(item.name) === metName,
      );
      if (dupIdx >= 0) {
        existingMetrics[dupIdx] = met;
      } else {
        existingMetrics.push(met);
      }
    }
  }
  merged.metrics = existingMetrics;

  return yaml.dump(merged, {
    noRefs: true,
    lineWidth: 120,
    sortKeys: false,
  });
}

export function createDomainDraftYaml(
  domain: string,
  datasourceName: string,
  displayName?: string | null,
): string {
  const draft: Record<string, unknown> = {
    version: '1.0',
    domain,
    display_name: displayName?.trim() || toDisplayLabel(domain),
    datasource: datasourceName,
    timezone: 'UTC',
    entities: [],
    metrics: [],
  };
  return yaml.dump(draft, {
    noRefs: true,
    lineWidth: 120,
    sortKeys: false,
  });
}

// ---------------------------------------------------------------------------
// Visual Modeling Bundle Mutation & Scaffold Preview Helpers
// ---------------------------------------------------------------------------

export type RelationshipCardinality =
  | 'one_to_one'
  | 'many_to_one'
  | 'one_to_many'
  | 'many_to_many';

export type JoinType = 'left' | 'inner';

export interface DomainExploratoryPolicyInput {
  enabled: boolean;
  allowedRoles: string[];
  maxRangeDays?: number | null;
  maxAggregations?: number | null;
  maxDimensions?: number | null;
  maxFilters?: number | null;
  maxAggregationFilters?: number | null;
  maxHaving?: number | null;
  maxJoinDepth?: number | null;
  maxLimit?: number | null;
}

export interface DomainMetadataPatch {
  displayName?: string | null;
  datasource?: string;
  timezone?: string;
  exploratory?: DomainExploratoryPolicyInput;
}

export interface MandatoryFilterInput {
  name: string;
  field: string;
  operator: string;
  value: unknown;
}

export interface EntityExploratoryPolicyInput {
  enabled: boolean;
  mandatoryFilters: MandatoryFilterInput[];
}

export interface DimensionInput {
  name: string;
  column: string;
  type: FieldDataType | string;
  description?: string | null;
  hidden?: boolean;
  allowLiveLookup?: boolean;
  sensitivity?: string | null;
}

export interface MeasureInput {
  name: string;
  column: string;
  type: 'integer' | 'decimal' | string;
  description?: string | null;
  allowExploratory?: boolean;
  nonAdditive?: boolean;
}

export interface EntityPatchInput {
  displayName?: string | null;
  description?: string | null;
  physicalTable?: string | null;
  virtualView?: string | null;
  primaryKey: string;
  defaultTimeDimension?: string | null;
  exploratory?: EntityExploratoryPolicyInput;
  dimensions: DimensionInput[];
  measures: MeasureInput[];
}

export interface RelationshipInput {
  name: string;
  targetEntity: string;
  cardinality: RelationshipCardinality | string;
  joinOn: string;
  joinType: JoinType | string;
  isDefault?: boolean;
  description?: string | null;
}

export interface MetricInput {
  name: string;
  displayName?: string | null;
  type: 'atomic' | 'derived' | 'composite';
  entity?: string | null;
  expression?: string | null;
  baseMetric?: string | null;
  baseExpression?: string | null;
  filters?: string[];
  nonAdditive?: boolean;
  unit?: string | null;
  description?: string | null;
}

export interface GlossaryInput {
  term: string;
  synonyms: string[];
  mappedMetrics: string[];
  definition?: string | null;
}

export interface ScaffoldPreviewSummary {
  entityName: string;
  physicalTable: string;
  primaryKey: string;
  defaultTimeDimension: string | null;
  partitionColumn: string | null;
  dimensions: Array<{ name: string; type: FieldDataType; isPk: boolean; isPartition: boolean }>;
  measures: Array<{ name: string; type: FieldDataType }>;
  starterMetrics: Array<{ name: string; expression: string }>;
}

export function buildScaffoldPreviewSummary(
  snapshot: StoredTableSnapshot,
  entityName: string,
): ScaffoldPreviewSummary {
  const cols = snapshot.columns_json;
  const pkCol = cols.find((c) => c.is_pk) ?? cols[0];
  const primaryKey = pkCol ? pkCol.name : 'id';
  const partitionColumn = extractPartitionColumn(snapshot);

  const typedCols = cols.map((col) => ({
    col,
    semanticType: mapSqlTypeToSemanticType(col.type),
  }));
  const partitionColEntry = partitionColumn
    ? typedCols.find((item) => item.col.name === partitionColumn)
    : undefined;
  const firstTimeEntry = typedCols.find((item) => isTimeType(item.semanticType));

  const defaultTimeDimension =
    partitionColEntry && isTimeType(partitionColEntry.semanticType)
      ? partitionColEntry.col.name
      : firstTimeEntry
        ? firstTimeEntry.col.name
        : partitionColEntry
          ? partitionColEntry.col.name
          : null;

  const dimensions: ScaffoldPreviewSummary['dimensions'] = [];
  const measures: ScaffoldPreviewSummary['measures'] = [];

  for (const { col, semanticType } of typedCols) {
    const isPk = col.name === primaryKey || col.is_pk;
    const isPartition = Boolean(partitionColumn && col.name === partitionColumn);
    const isForeignId = /^id$|_id$/i.test(col.name);
    if (isNumericType(semanticType) && !isPk && !isPartition && !isForeignId) {
      measures.push({ name: col.name, type: semanticType });
    } else {
      dimensions.push({ name: col.name, type: semanticType, isPk, isPartition });
    }
  }

  if (dimensions.length === 0 && primaryKey) {
    dimensions.push({ name: primaryKey, type: 'string', isPk: true, isPartition: false });
  }

  const starterMetrics: ScaffoldPreviewSummary['starterMetrics'] = [
    { name: `${entityName}_count`, expression: `COUNT(${primaryKey})` },
  ];
  if (measures.length > 0) {
    starterMetrics.push({
      name: `total_${measures[0].name}`,
      expression: `SUM(${measures[0].name})`,
    });
  }

  const physicalTable = snapshot.schema_name
    ? `${snapshot.schema_name}.${snapshot.table_name}`
    : snapshot.table_name;

  return {
    entityName,
    physicalTable,
    primaryKey,
    defaultTimeDimension,
    partitionColumn,
    dimensions,
    measures,
    starterMetrics,
  };
}

function dumpYaml(data: Record<string, unknown>): string {
  return yaml.dump(data, {
    noRefs: true,
    lineWidth: 120,
    sortKeys: false,
  });
}

function getOrderedBundlePaths(files: Record<string, string>, preferPrefix?: string): string[] {
  const cleanPaths = Object.keys(files)
    .map((p) => normalizeBundlePath(p))
    .filter(Boolean);

  return cleanPaths.sort((a, b) => {
    if (preferPrefix) {
      const aMatch = a.startsWith(preferPrefix) ? 0 : 1;
      const bMatch = b.startsWith(preferPrefix) ? 0 : 1;
      if (aMatch !== bMatch) return aMatch - bMatch;
    }
    if (a === 'domain.yaml') return -1;
    if (b === 'domain.yaml') return 1;
    return a.localeCompare(b);
  });
}

function findPrimaryDomainPath(files: Record<string, string>): string {
  if ('domain.yaml' in files) return 'domain.yaml';
  const keys = Object.keys(files);
  return keys[0] ?? 'domain.yaml';
}

function mutateSectionItem(
  files: Record<string, string>,
  section: 'entities' | 'metrics' | 'glossary',
  matchKey: 'name' | 'term',
  targetValue: string | null,
  mutator: (existing: Record<string, unknown> | null) => Record<string, unknown> | null,
  defaultTargetFile?: string,
): Record<string, string> {
  const nextFiles = { ...files };
  const prefix = section === 'entities' ? 'entities/' : section === 'metrics' ? 'metrics/' : undefined;
  const searchOrder = getOrderedBundlePaths(nextFiles, prefix);

  if (targetValue !== null) {
    for (const filePath of searchOrder) {
      const rawContent = nextFiles[filePath];
      if (!rawContent) continue;
      let doc: Record<string, unknown>;
      try {
        doc = parseSingleYamlMapping(filePath, rawContent);
      } catch {
        continue;
      }
      const list = doc[section];
      if (!Array.isArray(list)) continue;
      const idx = list.findIndex(
        (item) => isRecord(item) && asString(item[matchKey]) === targetValue,
      );
      if (idx === -1) continue;

      const updated = mutator(list[idx] as Record<string, unknown>);
      const nextList = [...list];
      if (updated === null) {
        nextList.splice(idx, 1);
      } else {
        nextList[idx] = updated;
      }
      doc[section] = nextList;
      nextFiles[filePath] = dumpYaml(doc);
      return nextFiles;
    }
  }

  // Not found or creating a new item -> append in defaultTargetFile (or primary domain.yaml)
  const created = mutator(null);
  if (created === null) {
    return nextFiles;
  }

  const targetPath =
    defaultTargetFile && defaultTargetFile in nextFiles
      ? defaultTargetFile
      : findPrimaryDomainPath(nextFiles);
  let doc: Record<string, unknown> = {};
  if (nextFiles[targetPath]?.trim()) {
    doc = parseSingleYamlMapping(targetPath, nextFiles[targetPath]);
  } else if (targetPath === 'domain.yaml') {
    doc = { version: '1.0', domain: 'new_domain', datasource: '', timezone: 'UTC' };
  }
  const list = Array.isArray(doc[section]) ? [...(doc[section] as unknown[])] : [];
  list.push(created);
  doc[section] = list;
  nextFiles[targetPath] = dumpYaml(doc);
  return nextFiles;
}

export function updateDomainMetadataInBundle(
  files: Record<string, string>,
  patch: DomainMetadataPatch,
): Record<string, string> {
  const targetPath = findPrimaryDomainPath(files);
  const existing = files[targetPath]?.trim()
    ? parseSingleYamlMapping(targetPath, files[targetPath])
    : { version: '1.0' };
  const nextDoc: Record<string, unknown> = { ...existing };
  if (patch.displayName !== undefined) {
    const clean = patch.displayName?.trim();
    if (clean) {
      nextDoc.display_name = clean;
    } else {
      delete nextDoc.display_name;
    }
  }
  if (patch.datasource !== undefined) {
    nextDoc.datasource = patch.datasource.trim();
  }
  if (patch.timezone !== undefined) {
    nextDoc.timezone = patch.timezone.trim() || 'UTC';
  }
  if (patch.exploratory !== undefined) {
    const policy = patch.exploratory;
    const out: Record<string, unknown> = isRecord(nextDoc.exploratory_queries)
      ? { ...nextDoc.exploratory_queries, enabled: policy.enabled }
      : { enabled: policy.enabled };
    const roles = policy.allowedRoles.map((role) => role.trim()).filter(Boolean);
    if (roles.length) out.allowed_roles = roles;
    else delete out.allowed_roles;
    const limits: Array<[keyof DomainExploratoryPolicyInput, string]> = [
      ['maxRangeDays', 'max_range_days'], ['maxAggregations', 'max_aggregations'],
      ['maxDimensions', 'max_dimensions'], ['maxFilters', 'max_filters'],
      ['maxAggregationFilters', 'max_aggregation_filters'], ['maxHaving', 'max_having'],
      ['maxJoinDepth', 'max_join_depth'], ['maxLimit', 'max_limit'],
    ];
    for (const [inputKey, yamlKey] of limits) {
      const value = policy[inputKey];
      if (typeof value === 'number' && Number.isInteger(value) && value > 0) out[yamlKey] = value;
      else delete out[yamlKey];
    }
    nextDoc.exploratory_queries = out;
  }
  return {
    ...files,
    [targetPath]: dumpYaml(nextDoc),
  };
}

function buildYamlDimension(
  dim: DimensionInput,
  existingDim?: Record<string, unknown>,
): Record<string, unknown> {
  const out: Record<string, unknown> = existingDim ? { ...existingDim } : {};
  out.name = dim.name.trim();
  out.column = dim.column.trim() || dim.name.trim();
  out.type = dim.type || 'string';
  if (dim.description?.trim()) {
    out.description = dim.description.trim();
  } else {
    delete out.description;
  }
  if (dim.hidden) {
    out.hidden = true;
  } else {
    delete out.hidden;
  }
  if (dim.allowLiveLookup) {
    out.allow_live_lookup = true;
  } else {
    delete out.allow_live_lookup;
  }
  if (dim.sensitivity?.trim()) {
    out.sensitivity = dim.sensitivity.trim();
  } else {
    delete out.sensitivity;
  }
  return out;
}

function buildYamlMeasure(
  meas: MeasureInput,
  existingMeas?: Record<string, unknown>,
): Record<string, unknown> {
  const out: Record<string, unknown> = existingMeas ? { ...existingMeas } : {};
  out.name = meas.name.trim();
  out.column = meas.column.trim() || meas.name.trim();
  out.type = meas.type === 'integer' ? 'integer' : 'decimal';
  if (meas.description?.trim()) {
    out.description = meas.description.trim();
  } else {
    delete out.description;
  }
  if (meas.allowExploratory) out.allow_exploratory = true;
  else delete out.allow_exploratory;
  if (meas.nonAdditive) out.non_additive = true;
  else delete out.non_additive;
  return out;
}

export function upsertEntityInBundle(
  files: Record<string, string>,
  entityName: string,
  patch: EntityPatchInput,
): Record<string, string> {
  return mutateSectionItem(files, 'entities', 'name', entityName, (existing) => {
    const base: Record<string, unknown> = existing ? { ...existing } : { name: entityName };
    if (patch.displayName?.trim()) {
      base.display_name = patch.displayName.trim();
    } else {
      delete base.display_name;
    }
    if (patch.description?.trim()) {
      base.description = patch.description.trim();
    } else {
      delete base.description;
    }

    const existingPs = isRecord(base.physical_source) ? { ...base.physical_source } : {};
    if (patch.physicalTable?.trim()) {
      existingPs.table = patch.physicalTable.trim();
      delete existingPs.virtual_view;
      base.physical_source = existingPs;
    } else if (patch.virtualView?.trim()) {
      existingPs.virtual_view = patch.virtualView.trim();
      delete existingPs.table;
      base.physical_source = existingPs;
    }

    base.primary_key = patch.primaryKey.trim();
    if (patch.defaultTimeDimension?.trim()) {
      base.default_time_dimension = patch.defaultTimeDimension.trim();
    } else {
      delete base.default_time_dimension;
    }
    if (patch.exploratory !== undefined) {
      const filters = patch.exploratory.mandatoryFilters
        .filter((filter) => filter.name.trim() && filter.field.trim() && filter.operator.trim())
        .map((filter) => ({ name: filter.name.trim(), field: filter.field.trim(), operator: filter.operator.trim(), value: filter.value }));
      base.exploratory = {
        ...(isRecord(base.exploratory) ? base.exploratory : {}),
        enabled: patch.exploratory.enabled,
        ...(filters.length ? { mandatory_filters: filters } : {}),
      };
      if (filters.length === 0) delete (base.exploratory as Record<string, unknown>).mandatory_filters;
    }

    const existingDims = Array.isArray(base.dimensions) ? base.dimensions : [];
    const existingDimByName = new Map<string, Record<string, unknown>>();
    for (const d of existingDims) {
      if (isRecord(d) && asString(d.name)) {
        existingDimByName.set(asString(d.name)!, d);
      }
    }
    base.dimensions = patch.dimensions
      .filter((d) => d.name.trim())
      .map((d) => buildYamlDimension(d, existingDimByName.get(d.name.trim())));

    const existingMeas = Array.isArray(base.measures) ? base.measures : [];
    const existingMeasByName = new Map<string, Record<string, unknown>>();
    for (const m of existingMeas) {
      if (isRecord(m) && asString(m.name)) {
        existingMeasByName.set(asString(m.name)!, m);
      }
    }
    const nextMeasures = patch.measures
      .filter((m) => m.name.trim())
      .map((m) => buildYamlMeasure(m, existingMeasByName.get(m.name.trim())));
    if (nextMeasures.length > 0) {
      base.measures = nextMeasures;
    } else {
      delete base.measures;
    }

    return base;
  });
}

export function removeEntityFromBundle(
  files: Record<string, string>,
  entityName: string,
): Record<string, string> {
  // 1. Remove the entity itself
  const nextFiles = mutateSectionItem(files, 'entities', 'name', entityName, () => null);

  // 2. Also remove dangling relationships on other entities pointing to entityName
  for (const filePath of Object.keys(nextFiles)) {
    const content = nextFiles[filePath];
    if (!content?.trim()) continue;
    let doc: Record<string, unknown>;
    try {
      doc = parseSingleYamlMapping(filePath, content);
    } catch {
      continue;
    }
    if (!Array.isArray(doc.entities)) continue;
    let changed = false;
    const updatedEntities = doc.entities.map((rawEnt) => {
      if (!isRecord(rawEnt) || !Array.isArray(rawEnt.relationships)) return rawEnt;
      const filteredRels = rawEnt.relationships.filter(
        (rel) => !(isRecord(rel) && asString(rel.target_entity) === entityName),
      );
      if (filteredRels.length !== rawEnt.relationships.length) {
        changed = true;
        const copy = { ...rawEnt };
        if (filteredRels.length > 0) {
          copy.relationships = filteredRels;
        } else {
          delete copy.relationships;
        }
        return copy;
      }
      return rawEnt;
    });
    if (changed) {
      doc.entities = updatedEntities;
      nextFiles[filePath] = dumpYaml(doc);
    }
  }
  return nextFiles;
}

function buildYamlRelationship(
  input: RelationshipInput,
  existingRel?: Record<string, unknown>,
): Record<string, unknown> {
  const out: Record<string, unknown> = existingRel ? { ...existingRel } : {};
  out.name = input.name.trim();
  out.target_entity = input.targetEntity.trim();
  out.cardinality = input.cardinality || 'many_to_one';
  out.join_on = input.joinOn.trim();
  out.join_type = input.joinType || 'left';
  if (input.isDefault) {
    out.is_default = true;
  } else {
    delete out.is_default;
  }
  if (input.description?.trim()) {
    out.description = input.description.trim();
  } else {
    delete out.description;
  }
  return out;
}

export function upsertRelationshipInBundle(
  files: Record<string, string>,
  sourceEntityName: string,
  originalMatch: { name: string; targetEntity: string } | null,
  input: RelationshipInput,
): Record<string, string> {
  return mutateSectionItem(files, 'entities', 'name', sourceEntityName, (existingEntity) => {
    if (!existingEntity) return null;
    const copy = { ...existingEntity };
    const existingRels = Array.isArray(copy.relationships)
      ? [...(copy.relationships as unknown[])]
      : [];

    const matchIdx = originalMatch
      ? existingRels.findIndex(
          (r) =>
            isRecord(r) &&
            asString(r.name) === originalMatch.name &&
            asString(r.target_entity) === originalMatch.targetEntity,
        )
      : -1;

    if (matchIdx >= 0) {
      const prev = existingRels[matchIdx] as Record<string, unknown>;
      existingRels[matchIdx] = buildYamlRelationship(input, prev);
    } else {
      existingRels.push(buildYamlRelationship(input));
    }
    copy.relationships = existingRels;
    return copy;
  });
}

export function removeRelationshipFromBundle(
  files: Record<string, string>,
  sourceEntityName: string,
  relName: string,
  targetEntity: string,
): Record<string, string> {
  return mutateSectionItem(files, 'entities', 'name', sourceEntityName, (existingEntity) => {
    if (!existingEntity) return null;
    const copy = { ...existingEntity };
    const existingRels = Array.isArray(copy.relationships) ? copy.relationships : [];
    const nextRels = existingRels.filter(
      (r) =>
        !(
          isRecord(r) &&
          asString(r.name) === relName &&
          asString(r.target_entity) === targetEntity
        ),
    );
    if (nextRels.length > 0) {
      copy.relationships = nextRels;
    } else {
      delete copy.relationships;
    }
    return copy;
  });
}

export function parseJoinExpression(
  joinOn: string,
  sourceEntity: string,
  targetEntity: string,
): { sourceColumn: string; targetColumn: string } | null {
  const match = /^\s*([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)\s*$/.exec(
    joinOn,
  );
  if (!match) return null;
  const [, leftEnt, leftCol, rightEnt, rightCol] = match;
  if (leftEnt === sourceEntity && rightEnt === targetEntity) {
    return { sourceColumn: leftCol, targetColumn: rightCol };
  }
  if (leftEnt === targetEntity && rightEnt === sourceEntity) {
    return { sourceColumn: rightCol, targetColumn: leftCol };
  }
  return { sourceColumn: leftCol, targetColumn: rightCol };
}

export function suggestRelationshipName(
  sourceEntity: ParsedEntity,
  targetEntityName: string,
): string {
  const existingNames = new Set(sourceEntity.relationships.map((r) => r.name));
  const singular =
    targetEntityName.endsWith('s') && targetEntityName.length > 2
      ? targetEntityName.slice(0, -1)
      : targetEntityName;
  if (!existingNames.has(singular)) return singular;
  if (!existingNames.has(targetEntityName)) return targetEntityName;
  let counter = 2;
  while (existingNames.has(`${singular}_${counter}`)) {
    counter += 1;
  }
  return `${singular}_${counter}`;
}

export function upsertMetricInBundle(
  files: Record<string, string>,
  originalName: string | null,
  input: MetricInput,
): Record<string, string> {
  return mutateSectionItem(files, 'metrics', 'name', originalName, (existing) => {
    const out: Record<string, unknown> = existing ? { ...existing } : {};
    out.name = input.name.trim();
    if (input.displayName?.trim()) {
      out.display_name = input.displayName.trim();
    } else {
      delete out.display_name;
    }
    out.type = input.type;

    // Enforce metric shape invariants matching backend yaml_schema.MetricDef
    delete out.entity;
    delete out.expression;
    delete out.base_metric;
    delete out.base_expression;
    delete out.filters;

    if (input.type === 'atomic') {
      if (input.entity?.trim()) out.entity = input.entity.trim();
      if (input.expression?.trim()) out.expression = input.expression.trim();
    } else if (input.type === 'derived') {
      if (input.baseMetric?.trim()) {
        out.base_metric = input.baseMetric.trim();
      } else {
        if (input.entity?.trim()) out.entity = input.entity.trim();
        if (input.baseExpression?.trim()) out.base_expression = input.baseExpression.trim();
      }
      const cleanFilters = (input.filters ?? []).map((f) => f.trim()).filter(Boolean);
      if (cleanFilters.length > 0) {
        out.filters = cleanFilters;
      }
    } else if (input.type === 'composite') {
      if (input.expression?.trim()) out.expression = input.expression.trim();
    }

    if (input.nonAdditive) {
      out.non_additive = true;
    } else {
      delete out.non_additive;
    }
    if (input.unit?.trim()) {
      out.unit = input.unit.trim();
    } else {
      delete out.unit;
    }
    if (input.description?.trim()) {
      out.description = input.description.trim();
    } else {
      delete out.description;
    }
    return out;
  });
}

export function removeMetricFromBundle(
  files: Record<string, string>,
  metricName: string,
): Record<string, string> {
  return mutateSectionItem(files, 'metrics', 'name', metricName, () => null);
}

export function upsertGlossaryInBundle(
  files: Record<string, string>,
  originalTerm: string | null,
  input: GlossaryInput,
): Record<string, string> {
  const defaultFile = 'glossary.yaml' in files ? 'glossary.yaml' : undefined;
  return mutateSectionItem(
    files,
    'glossary',
    'term',
    originalTerm,
    (existing) => {
      const out: Record<string, unknown> = existing ? { ...existing } : {};
      out.term = input.term.trim();
      const synonyms = input.synonyms.map((s) => s.trim()).filter(Boolean);
      if (synonyms.length > 0) {
        out.synonyms = synonyms;
      } else {
        delete out.synonyms;
      }
      const mapped = input.mappedMetrics.map((m) => m.trim()).filter(Boolean);
      if (mapped.length > 0) {
        out.mapped_metrics = mapped;
      } else {
        delete out.mapped_metrics;
      }
      if (input.definition?.trim()) {
        out.definition = input.definition.trim();
      } else {
        delete out.definition;
      }
      return out;
    },
    defaultFile,
  );
}

export function removeGlossaryFromBundle(
  files: Record<string, string>,
  term: string,
): Record<string, string> {
  return mutateSectionItem(files, 'glossary', 'term', term, () => null);
}
