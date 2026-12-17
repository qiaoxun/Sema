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
  dimensions: ParsedDimension[];
  measures: ParsedMeasure[];
  relationships: ParsedRelationship[];
  metricCount: number;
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
}

export interface ParsedGlossaryEntry {
  term: string;
  synonyms: string[];
  mappedMetrics: string[];
  definition: string | null;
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
): void {
  const items = part[section];
  if (items === undefined || items === null) {
    return;
  }
  if (!Array.isArray(items)) {
    throw new Error(`${filePath}: Section '${section}' must be a list.`);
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

function mergeYamlBundleFiles(files: Record<string, string>): Record<string, unknown> {
  const normalized: Record<string, string> = {};
  for (const [rawPath, content] of Object.entries(files)) {
    const cleanPath = normalizeBundlePath(rawPath);
    if (cleanPath) {
      normalized[cleanPath] = content;
    }
  }

  const keys = Object.keys(normalized);
  if (keys.length === 0) {
    return {};
  }

  if (keys.length === 1 && !('domain.yaml' in normalized)) {
    const onlyKey = keys[0];
    return parseSingleYamlMapping(onlyKey, normalized[onlyKey]);
  }

  if (!('domain.yaml' in normalized)) {
    throw new Error('Missing required domain.yaml in multi-file bundle.');
  }

  const merged: Record<string, unknown> = {
    ...parseSingleYamlMapping('domain.yaml', normalized['domain.yaml']),
  };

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
      mergeSectionArray(merged, partData, section, partPath);
    }
  }

  const mergeFiles: Array<[string, string]> = [
    ['glossary.yaml', 'glossary'],
    ['verified_queries.yaml', 'verified_queries'],
  ];

  for (const [fileName, section] of mergeFiles) {
    if (!(fileName in normalized)) continue;
    const partData = parseSingleYamlMapping(fileName, normalized[fileName]);
    mergeSectionArray(merged, partData, section, fileName);
  }

  return merged;
}

export function parseDomainBundleYaml(files: Record<string, string>): ParsedDomainPreview {
  let merged: Record<string, unknown>;
  try {
    merged = mergeYamlBundleFiles(files);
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
        dimensions,
        measures,
        relationships,
        metricCount: metricCountByEntity.get(entityName) ?? 0,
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

    if (isNumericType(semanticType) && !isPk && !isPart) {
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
