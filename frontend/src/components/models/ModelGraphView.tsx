import {
  Background,
  Controls,
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  ReactFlowProvider,
  applyNodeChanges,
  useReactFlow,
  useUpdateNodeInternals,
  type Connection,
  type Edge,
  type Node,
  type NodeChange,
  type NodeProps,
} from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import {
  ChevronDown,
  ChevronRight,
  EyeOff,
  GitFork,
  Hash,
  Key,
  Layers,
  LayoutGrid,
  ShieldAlert,
  Table2,
} from 'lucide-react';
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type DragEvent,
} from 'react';
import { useI18n } from '../../lib/i18n';
import { useTheme } from '../../lib/theme';
import {
  parseJoinExpression,
  type ParsedDomainPreview,
  type ParsedEntity,
  type ParsedRelationship,
} from '../../lib/yamlParser';
import { SL_TABLE_DRAG_MIME, type DraggedTablePayload } from './TablesPalette';

export interface SelectedRelationshipKey {
  sourceEntity: string;
  targetEntity: string;
  name: string;
}

export interface ConnectionDraft {
  sourceEntity: string;
  targetEntity: string;
  sourceColumn?: string;
  targetColumn?: string;
}

interface EntityNodeData extends Record<string, unknown> {
  entity: ParsedEntity;
  isSelected: boolean;
  isExternal?: boolean;
  isCollapsed: boolean;
  onToggleCollapse: (entityName: string) => void;
  pkLabel: string;
  dimsLabel: string;
  metricsLabel: string;
  expandLabel: string;
  collapseLabel: string;
}

type EntityFlowNode = Node<EntityNodeData, 'entityNode'>;
type NodePositionMap = Record<string, { x: number; y: number }>;

const LAYOUT_STORAGE_PREFIX = 'sl_model_graph_layout_v1:';

function formatCardinality(cardinality: string): string {
  switch (cardinality) {
    case 'one_to_one':
      return '1:1';
    case 'many_to_one':
      return 'N:1';
    case 'one_to_many':
      return '1:N';
    case 'many_to_many':
      return 'M:N';
    default:
      return cardinality;
  }
}

function loadSavedPositions(domain: string): NodePositionMap {
  if (!domain) return {};
  try {
    const raw = localStorage.getItem(`${LAYOUT_STORAGE_PREFIX}${domain}`);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (typeof parsed !== 'object' || parsed === null) return {};
    return parsed as NodePositionMap;
  } catch {
    return {};
  }
}

function savePositions(domain: string, positions: NodePositionMap): void {
  if (!domain) return;
  try {
    localStorage.setItem(`${LAYOUT_STORAGE_PREFIX}${domain}`, JSON.stringify(positions));
  } catch {
    // Ignore storage quota errors
  }
}

function computeAutoLayout(
  entities: ParsedEntity[],
  relationships: ParsedRelationship[],
  externalNames: string[],
): NodePositionMap {
  const allNames = [...entities.map((e) => e.name), ...externalNames];
  if (allNames.length === 0) return {};

  // Compute topological column level: targets sit to the right of sources when acyclic
  const inDegree = new Map<string, number>();
  const adj = new Map<string, string[]>();
  for (const name of allNames) {
    inDegree.set(name, 0);
    adj.set(name, []);
  }
  for (const rel of relationships) {
    if (!adj.has(rel.sourceEntity) || !inDegree.has(rel.targetEntity)) continue;
    if (rel.sourceEntity === rel.targetEntity) continue;
    adj.get(rel.sourceEntity)!.push(rel.targetEntity);
    inDegree.set(rel.targetEntity, (inDegree.get(rel.targetEntity) ?? 0) + 1);
  }

  const level = new Map<string, number>();
  const queue: string[] = [];
  for (const [name, deg] of inDegree.entries()) {
    if (deg === 0) {
      level.set(name, 0);
      queue.push(name);
    }
  }

  let head = 0;
  while (head < queue.length) {
    const curr = queue[head++];
    const currLevel = level.get(curr) ?? 0;
    for (const next of adj.get(curr) ?? []) {
      const candidate = currLevel + 1;
      if ((level.get(next) ?? -1) < candidate) {
        level.set(next, candidate);
      }
      const nextDeg = (inDegree.get(next) ?? 0) - 1;
      inDegree.set(next, nextDeg);
      if (nextDeg === 0) {
        queue.push(next);
      }
    }
  }

  // Fallback columns for any cycle or unvisited nodes
  let maxLevel = 0;
  for (const lvl of level.values()) {
    if (lvl > maxLevel) maxLevel = lvl;
  }
  for (const name of allNames) {
    if (!level.has(name)) {
      level.set(name, maxLevel === 0 ? 0 : 1);
    }
  }

  const buckets = new Map<number, string[]>();
  for (const name of allNames) {
    const col = level.get(name) ?? 0;
    if (!buckets.has(col)) buckets.set(col, []);
    buckets.get(col)!.push(name);
  }

  // If everything sits in column 0 (no relationships yet), arrange into a clean 2-col grid
  const positions: NodePositionMap = {};
  if (buckets.size === 1 && allNames.length > 1) {
    allNames.forEach((name, idx) => {
      positions[name] = {
        x: (idx % 2) * 350 + 40,
        y: Math.floor(idx / 2) * 280 + 40,
      };
    });
    return positions;
  }

  const sortedCols = [...buckets.keys()].sort((a, b) => a - b);
  for (const col of sortedCols) {
    const names = buckets.get(col)!;
    names.forEach((name, rowIdx) => {
      positions[name] = {
        x: col * 370 + 40,
        y: rowIdx * 280 + 40,
      };
    });
  }
  return positions;
}

function EntityCardNode({ id, data }: NodeProps<EntityFlowNode>) {
  const {
    entity,
    isSelected,
    isExternal,
    isCollapsed,
    onToggleCollapse,
    pkLabel,
    dimsLabel,
    metricsLabel,
    expandLabel,
    collapseLabel,
  } = data;

  const updateNodeInternals = useUpdateNodeInternals();
  const sourceLabel = entity.physicalTable ?? entity.virtualView ?? (isExternal ? 'external' : '—');

  const fields = useMemo(() => {
    const items: Array<{
      name: string;
      type: string;
      kind: 'dimension' | 'measure';
      isPk: boolean;
      isPartition: boolean;
      hidden: boolean;
      sensitivity: string | null;
    }> = [];

    for (const dim of entity.dimensions) {
      items.push({
        name: dim.name,
        type: dim.type,
        kind: 'dimension',
        isPk: dim.name === entity.primaryKey,
        isPartition: dim.isPartition,
        hidden: dim.hidden,
        sensitivity: dim.sensitivity,
      });
    }
    for (const meas of entity.measures) {
      items.push({
        name: meas.name,
        type: meas.type,
        kind: 'measure',
        isPk: false,
        isPartition: false,
        hidden: false,
        sensitivity: null,
      });
    }

    // Put Primary Key first, then partition, then rest
    return items.sort((a, b) => {
      if (a.isPk !== b.isPk) return a.isPk ? -1 : 1;
      if (a.isPartition !== b.isPartition) return a.isPartition ? -1 : 1;
      return 0;
    });
  }, [entity.dimensions, entity.measures, entity.primaryKey]);

  useEffect(() => {
    updateNodeInternals(id);
  }, [id, isCollapsed, fields.length, updateNodeInternals]);

  return (
    <div
      data-testid={`graph-entity-node-${entity.name}`}
      className={`min-w-[265px] max-w-[300px] rounded-lg border shadow-sm transition-colors ${
        isSelected
          ? 'border-[var(--sl-accent)] ring-2 ring-[var(--sl-accent)]/25 bg-[var(--sl-surface)]'
          : isExternal
            ? 'border-dashed border-[var(--sl-border-strong)] bg-[var(--sl-bg)] opacity-85'
            : 'border-[var(--sl-border-strong)] bg-[var(--sl-surface)] hover:border-[var(--sl-accent)]'
      }`}
    >
      {/* Card Header with entity-level connection handles */}
      <div className="relative px-3 py-2 border-b border-[var(--sl-border)] bg-[var(--sl-surface-elevated)] rounded-t-lg">
        <Handle
          id="__entity_target__"
          type="target"
          position={Position.Left}
          className="!w-2.5 !h-2.5 !-left-1.5 !bg-[var(--sl-accent)] !border-2 !border-[var(--sl-surface)]"
        />
        <Handle
          id="__entity_source__"
          type="source"
          position={Position.Right}
          className="!w-2.5 !h-2.5 !-right-1.5 !bg-[var(--sl-accent)] !border-2 !border-[var(--sl-surface)]"
        />

        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <div className="font-mono text-xs font-bold text-[var(--sl-ink)] truncate">
              {entity.name}
            </div>
            {entity.displayName && (
              <div className="text-[11px] text-[var(--sl-ink-muted)] truncate">
                {entity.displayName}
              </div>
            )}
          </div>

          <div className="flex items-center gap-1 shrink-0">
            {entity.relationships.length > 0 && (
              <span className="font-mono text-[10px] px-1.5 py-0.5 rounded bg-[var(--sl-accent-soft)] text-[var(--sl-accent)]">
                {entity.relationships.length} rel
              </span>
            )}
            {!isExternal && fields.length > 0 && (
              <button
                type="button"
                className="nodrag nopan p-0.5 rounded hover:bg-[var(--sl-bg)] text-[var(--sl-ink-subtle)] hover:text-[var(--sl-ink)]"
                aria-label={isCollapsed ? expandLabel : collapseLabel}
                title={isCollapsed ? expandLabel : collapseLabel}
                onClick={(e) => {
                  e.stopPropagation();
                  onToggleCollapse(entity.name);
                }}
              >
                {isCollapsed ? (
                  <ChevronRight className="w-3.5 h-3.5" />
                ) : (
                  <ChevronDown className="w-3.5 h-3.5" />
                )}
              </button>
            )}
          </div>
        </div>

        <div className="mt-1 flex items-center gap-1 text-[10px] font-mono text-[var(--sl-ink-subtle)] truncate">
          <Table2 className="w-3 h-3 shrink-0" />
          <span className="truncate">{sourceLabel}</span>
        </div>
      </div>

      {/* Expandable Field Rows with per-field drag handles */}
      {!isExternal && !isCollapsed && fields.length > 0 && (
        <div
          className="nopan nowheel max-h-52 overflow-y-auto divide-y divide-[var(--sl-border)]/60"
          onScroll={() => updateNodeInternals(id)}
        >
          {fields.map((field) => (
            <div
              key={`${field.kind}:${field.name}`}
              data-testid={`graph-field-row-${entity.name}-${field.name}`}
              className="relative group flex items-center justify-between gap-2 px-3 py-1 text-[11px] font-mono hover:bg-[var(--sl-accent-soft)]/35 transition-colors"
            >
              <Handle
                id={`target:${field.name}`}
                type="target"
                position={Position.Left}
                className="nodrag !w-2 !h-2 !-left-1 !bg-[var(--sl-border-strong)] group-hover:!bg-[var(--sl-accent)] !border-0 transition-colors"
              />

              <div className="flex items-center gap-1.5 min-w-0">
                {field.isPk ? (
                  <Key className="w-3 h-3 text-[var(--sl-amber)] shrink-0" />
                ) : field.kind === 'measure' ? (
                  <Hash className="w-3 h-3 text-[var(--sl-emerald)] shrink-0" />
                ) : (
                  <span className="w-1.5 h-1.5 rounded-full bg-[var(--sl-ink-subtle)]/60 mx-[3px] shrink-0" />
                )}
                <span
                  className={`truncate ${
                    field.kind === 'measure'
                      ? 'text-[var(--sl-emerald)] font-medium'
                      : 'text-[var(--sl-ink)]'
                  }`}
                >
                  {field.name}
                </span>
                {field.hidden && (
                  <EyeOff className="w-2.5 h-2.5 text-[var(--sl-ink-subtle)] shrink-0" />
                )}
                {field.sensitivity && (
                  <ShieldAlert className="w-2.5 h-2.5 text-[var(--sl-crimson)] shrink-0" />
                )}
                {field.isPartition && (
                  <Layers className="w-2.5 h-2.5 text-[var(--sl-amber)] shrink-0" />
                )}
              </div>

              <span className="text-[10px] text-[var(--sl-ink-subtle)] shrink-0">
                {field.type}
              </span>

              <Handle
                id={`source:${field.name}`}
                type="source"
                position={Position.Right}
                className="nodrag !w-2 !h-2 !-right-1 !bg-[var(--sl-border-strong)] group-hover:!bg-[var(--sl-accent)] !border-0 transition-colors"
              />
            </div>
          ))}
        </div>
      )}

      {/* Card Footer Summary */}
      <div className="px-3 py-1.5 border-t border-[var(--sl-border)] flex flex-wrap items-center gap-1.5 text-[10px] font-mono bg-[var(--sl-surface)] rounded-b-lg">
        {entity.primaryKey && (
          <span className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] border border-[var(--sl-amber)]/30">
            <Key className="w-2.5 h-2.5" />
            <span>
              {pkLabel}: {entity.primaryKey}
            </span>
          </span>
        )}
        <span className="px-1.5 py-0.5 rounded bg-[var(--sl-bg)] text-[var(--sl-ink-muted)] border border-[var(--sl-border)]">
          {dimsLabel}: {entity.dimensions.length}
        </span>
        <span className="px-1.5 py-0.5 rounded bg-[var(--sl-emerald-soft)] text-[var(--sl-emerald)] border border-[var(--sl-emerald)]/30">
          {metricsLabel}: {entity.metricCount}
        </span>
      </div>
    </div>
  );
}

const nodeTypes = {
  entityNode: EntityCardNode,
};

interface ModelGraphViewProps {
  preview: ParsedDomainPreview;
  selectedEntity: string | null;
  selectedRelationship: SelectedRelationshipKey | null;
  onSelectEntity: (entityName: string) => void;
  onSelectRelationship: (rel: SelectedRelationshipKey) => void;
  onClearSelection: () => void;
  onCreateRelationship: (draft: ConnectionDraft) => void;
  onDropTable?: (payload: DraggedTablePayload) => string | null;
}

function parseColumnHandle(handleId: string | null | undefined, prefix: 'source:' | 'target:'): string | undefined {
  if (!handleId || !handleId.startsWith(prefix)) return undefined;
  const col = handleId.slice(prefix.length).trim();
  return col || undefined;
}

function ModelGraphCanvasInner({
  preview,
  selectedEntity,
  selectedRelationship,
  onSelectEntity,
  onSelectRelationship,
  onClearSelection,
  onCreateRelationship,
  onDropTable,
}: ModelGraphViewProps) {
  const { t } = useI18n();
  const { theme } = useTheme();
  const { screenToFlowPosition, fitView } = useReactFlow();

  const [collapsedMap, setCollapsedMap] = useState<Record<string, boolean>>({});
  const [positionMap, setPositionMap] = useState<NodePositionMap>(() =>
    loadSavedPositions(preview.domain),
  );
  const [nodes, setNodes] = useState<EntityFlowNode[]>([]);

  const pendingDropPosRef = useRef<{ x: number; y: number } | null>(null);
  const loadedDomainRef = useRef<string>(preview.domain);

  // Reload saved coordinates when switching domain
  useEffect(() => {
    if (loadedDomainRef.current !== preview.domain) {
      loadedDomainRef.current = preview.domain;
      setPositionMap(loadSavedPositions(preview.domain));
      setCollapsedMap({});
    }
  }, [preview.domain]);

  const handleToggleCollapse = useCallback((entityName: string) => {
    setCollapsedMap((prev) => ({
      ...prev,
      [entityName]: !prev[entityName],
    }));
  }, []);

  const pkLabel = t('models.graphPkLabel');
  const dimsLabel = t('models.graphDimsLabel');
  const metricsLabel = t('models.graphMetricsLabel');
  const expandLabel = t('models.graphExpandFields');
  const collapseLabel = t('models.graphCollapseFields');

  const { entityList, externalEntities } = useMemo(() => {
    const knownNames = new Set(preview.entities.map((e) => e.name));
    const externals: ParsedEntity[] = [];
    for (const rel of preview.relationships) {
      if (!knownNames.has(rel.targetEntity)) {
        knownNames.add(rel.targetEntity);
        externals.push({
          name: rel.targetEntity,
          displayName: null,
          description: null,
          primaryKey: '',
          defaultTimeDimension: null,
          physicalTable: null,
          virtualView: null,
          partitionColumn: null,
          partitionDimension: null,
          partitionFormat: null,
          caveats: [],
          exploratory: { enabled: false, mandatoryFilters: [] },
          dimensions: [],
          measures: [],
          relationships: [],
          metricCount: 0,
        });
      }
    }
    return { entityList: preview.entities, externalEntities: externals };
  }, [preview.entities, preview.relationships]);

  // Add default positions for newly arrived entities, and build flow nodes cleanly
  useEffect(() => {
    const allEntities = [...entityList, ...externalEntities];
    const autoDefaults = computeAutoLayout(
      entityList,
      preview.relationships,
      externalEntities.map((e) => e.name),
    );

    const missing = allEntities.filter((e) => !positionMap[e.name]);
    let effectivePositions = positionMap;
    if (missing.length > 0) {
      const nextPos: NodePositionMap = { ...positionMap };
      for (const ent of missing) {
        if (pendingDropPosRef.current) {
          nextPos[ent.name] = pendingDropPosRef.current;
          pendingDropPosRef.current = null;
        } else {
          nextPos[ent.name] = autoDefaults[ent.name] ?? { x: 40, y: 40 };
        }
      }
      effectivePositions = nextPos;
      savePositions(preview.domain, nextPos);
      setPositionMap(nextPos);
    }

    const nextNodes: EntityFlowNode[] = allEntities.map((entity) => {
      const isExternal = !entityList.some((e) => e.name === entity.name);
      return {
        id: entity.name,
        type: 'entityNode',
        position: effectivePositions[entity.name] ?? { x: 40, y: 40 },
        data: {
          entity,
          isSelected: selectedEntity === entity.name,
          isExternal,
          isCollapsed: Boolean(collapsedMap[entity.name]),
          onToggleCollapse: handleToggleCollapse,
          pkLabel,
          dimsLabel,
          metricsLabel,
          expandLabel,
          collapseLabel,
        },
      };
    });

    setNodes(nextNodes);
  }, [
    entityList,
    externalEntities,
    preview.relationships,
    preview.domain,
    positionMap,
    selectedEntity,
    collapsedMap,
    handleToggleCollapse,
    pkLabel,
    dimsLabel,
    metricsLabel,
    expandLabel,
    collapseLabel,
  ]);

  const entityFieldSets = useMemo(() => {
    const map = new Map<string, Set<string>>();
    for (const ent of preview.entities) {
      const fields = new Set<string>();
      ent.dimensions.forEach((d) => fields.add(d.name));
      ent.measures.forEach((m) => fields.add(m.name));
      map.set(ent.name, fields);
    }
    return map;
  }, [preview.entities]);

  const edges = useMemo<Edge[]>(() => {
    return preview.relationships.map((rel, idx) => {
      const card = formatCardinality(rel.cardinality);
      const joinCols = parseJoinExpression(rel.joinOn, rel.sourceEntity, rel.targetEntity);
      const sourceFields = entityFieldSets.get(rel.sourceEntity);
      const targetFields = entityFieldSets.get(rel.targetEntity);

      const useFieldSource =
        joinCols &&
        !collapsedMap[rel.sourceEntity] &&
        sourceFields?.has(joinCols.sourceColumn);
      const useFieldTarget =
        joinCols &&
        !collapsedMap[rel.targetEntity] &&
        targetFields?.has(joinCols.targetColumn);

      const isEdgeSelected = Boolean(
        selectedRelationship &&
          selectedRelationship.sourceEntity === rel.sourceEntity &&
          selectedRelationship.targetEntity === rel.targetEntity &&
          selectedRelationship.name === rel.name,
      );

      const joinSuffix = rel.joinOn ? ` · ${rel.joinOn}` : '';
      return {
        id: `${rel.sourceEntity}->${rel.targetEntity}:${rel.name}:${idx}`,
        source: rel.sourceEntity,
        target: rel.targetEntity,
        sourceHandle: useFieldSource ? `source:${joinCols.sourceColumn}` : '__entity_source__',
        targetHandle: useFieldTarget ? `target:${joinCols.targetColumn}` : '__entity_target__',
        label: `${card} · ${rel.name}${joinSuffix}`,
        animated: rel.isDefault || isEdgeSelected,
        data: { relationship: rel },
        markerEnd: {
          type: MarkerType.ArrowClosed,
          width: 16,
          height: 16,
          color: isEdgeSelected ? '#f59e0b' : 'var(--sl-accent)',
        },
        style: {
          stroke: isEdgeSelected ? '#f59e0b' : 'var(--sl-accent)',
          strokeWidth: isEdgeSelected ? 2.6 : 1.6,
        },
        labelStyle: {
          fontSize: 10,
          fontFamily: '"JetBrains Mono", monospace',
          fill: 'var(--sl-ink)',
          fontWeight: isEdgeSelected ? 700 : 500,
        },
        labelBgStyle: {
          fill: 'var(--sl-surface)',
          fillOpacity: 0.94,
          stroke: isEdgeSelected ? '#f59e0b' : 'var(--sl-border)',
          strokeWidth: 1,
        },
        labelBgPadding: [6, 3],
        labelBgBorderRadius: 4,
      };
    });
  }, [preview.relationships, entityFieldSets, collapsedMap, selectedRelationship]);

  const handleNodesChange = useCallback((changes: NodeChange<EntityFlowNode>[]) => {
    setNodes((curr) => applyNodeChanges(changes, curr));
  }, []);

  const handleNodeDragStop = useCallback(
    (_event: unknown, node: EntityFlowNode) => {
      setPositionMap((prev) => {
        const next = { ...prev, [node.id]: node.position };
        savePositions(preview.domain, next);
        return next;
      });
    },
    [preview.domain],
  );

  const handleConnect = useCallback(
    (connection: Connection) => {
      if (!connection.source || !connection.target) return;
      if (connection.source === connection.target) return;
      const sourceColumn = parseColumnHandle(connection.sourceHandle, 'source:');
      const targetColumn = parseColumnHandle(connection.targetHandle, 'target:');
      onCreateRelationship({
        sourceEntity: connection.source,
        targetEntity: connection.target,
        sourceColumn,
        targetColumn,
      });
    },
    [onCreateRelationship],
  );

  const handleAutoLayout = useCallback(() => {
    const computed = computeAutoLayout(
      entityList,
      preview.relationships,
      externalEntities.map((e) => e.name),
    );
    setPositionMap(computed);
    savePositions(preview.domain, computed);
    setNodes((curr) =>
      curr.map((node) => ({
        ...node,
        position: computed[node.id] ?? node.position,
      })),
    );
    setTimeout(() => {
      void fitView({ padding: 0.2, duration: 250 });
    }, 30);
  }, [entityList, externalEntities, preview.relationships, preview.domain, fitView]);

  const handleDragOver = useCallback((e: DragEvent<HTMLDivElement>) => {
    if (e.dataTransfer.types.includes(SL_TABLE_DRAG_MIME)) {
      e.preventDefault();
      e.dataTransfer.dropEffect = 'copy';
    }
  }, []);

  const handleDrop = useCallback(
    (e: DragEvent<HTMLDivElement>) => {
      const raw = e.dataTransfer.getData(SL_TABLE_DRAG_MIME);
      if (!raw || !onDropTable) return;
      e.preventDefault();
      try {
        const payload = JSON.parse(raw) as DraggedTablePayload;
        let dropCoords = { x: 120, y: 120 };
        try {
          const flowPos = screenToFlowPosition({ x: e.clientX, y: e.clientY });
          if (Number.isFinite(flowPos.x) && Number.isFinite(flowPos.y)) {
            dropCoords = {
              x: Math.round(flowPos.x),
              y: Math.round(flowPos.y),
            };
          }
        } catch {
          // Fallback to default coordinates in headless environments
        }
        pendingDropPosRef.current = dropCoords;
        const addedName = onDropTable(payload);
        if (addedName && pendingDropPosRef.current) {
          const coords = pendingDropPosRef.current;
          setPositionMap((prev) => {
            const next = { ...prev, [addedName]: coords };
            savePositions(preview.domain, next);
            return next;
          });
        }
      } catch {
        pendingDropPosRef.current = null;
      }
    },
    [onDropTable, preview.domain, screenToFlowPosition],
  );

  if (preview.parseError) {
    return (
      <div
        data-testid="model-graph-parse-error"
        className="h-[580px] flex flex-col items-center justify-center p-6 text-center space-y-2"
      >
        <div className="font-mono text-xs font-semibold text-[var(--sl-crimson)]">
          {t('models.graphParseError')}
        </div>
        <p className="font-mono text-xs text-[var(--sl-ink-muted)] max-w-md break-words">
          {preview.parseError}
        </p>
      </div>
    );
  }

  return (
    <div
      data-testid="model-graph-view"
      onDragOver={handleDragOver}
      onDrop={handleDrop}
      className="h-[580px] w-full relative bg-[var(--sl-bg)]/40"
    >
      {/* Top Canvas Controls & Counts */}
      <div className="absolute top-2.5 right-2.5 z-10 flex items-center gap-2">
        <div className="flex items-center gap-2 px-2.5 py-1 rounded border border-[var(--sl-border)] bg-[var(--sl-surface)]/95 font-mono text-[10px] text-[var(--sl-ink-muted)] shadow-sm">
          <span>
            {t('models.inspectorEntities')}: {preview.entities.length}
          </span>
          <span>·</span>
          <span>
            {t('models.graphRelationshipsCount')}: {edges.length}
          </span>
        </div>

        <button
          type="button"
          data-testid="graph-auto-layout-btn"
          onClick={handleAutoLayout}
          disabled={nodes.length === 0}
          className="inline-flex items-center gap-1 px-2.5 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)]/95 hover:border-[var(--sl-accent)] text-[11px] font-medium text-[var(--sl-ink)] shadow-sm transition-colors disabled:opacity-50"
        >
          <LayoutGrid className="w-3 h-3 text-[var(--sl-accent)]" />
          <span>{t('models.graphAutoLayout')}</span>
        </button>
      </div>

      {/* Interactive Drag Hint */}
      {nodes.length > 0 && (
        <div className="pointer-events-none absolute bottom-2.5 left-14 z-10 hidden sm:flex items-center gap-1.5 px-2.5 py-1 rounded border border-[var(--sl-border)] bg-[var(--sl-surface)]/90 text-[10px] font-mono text-[var(--sl-ink-subtle)] shadow-sm">
          <GitFork className="w-3 h-3 text-[var(--sl-accent)]" />
          <span>{t('models.graphDragConnectHint')}</span>
        </div>
      )}

      {nodes.length === 0 ? (
        <div
          data-testid="model-graph-empty"
          className="h-full flex flex-col items-center justify-center p-6 text-center space-y-2"
        >
          <Table2 className="w-8 h-8 text-[var(--sl-ink-subtle)] opacity-60" />
          <div className="text-xs font-medium text-[var(--sl-ink-muted)] max-w-sm">
            {t('models.graphEmptyVisual')}
          </div>
        </div>
      ) : (
        <ReactFlow
          nodes={nodes}
          edges={edges}
          nodeTypes={nodeTypes}
          colorMode={theme}
          fitView
          fitViewOptions={{ padding: 0.2 }}
          onNodesChange={handleNodesChange}
          onNodeDragStop={handleNodeDragStop}
          onConnect={handleConnect}
          onNodeClick={(_event, node) => {
            onSelectEntity(node.id);
          }}
          onEdgeClick={(_event, edge) => {
            const rel = (edge.data as { relationship?: ParsedRelationship } | undefined)
              ?.relationship;
            if (rel) {
              onSelectRelationship({
                sourceEntity: rel.sourceEntity,
                targetEntity: rel.targetEntity,
                name: rel.name,
              });
            }
          }}
          onPaneClick={() => onClearSelection()}
          proOptions={{ hideAttribution: true }}
        >
          <Background gap={20} size={1} />
          <Controls showInteractive={false} />
        </ReactFlow>
      )}
    </div>
  );
}

export function ModelGraphView(props: ModelGraphViewProps) {
  return (
    <ReactFlowProvider>
      <ModelGraphCanvasInner {...props} />
    </ReactFlowProvider>
  );
}
