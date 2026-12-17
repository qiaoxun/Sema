import {
  Background,
  Controls,
  Handle,
  MarkerType,
  Position,
  ReactFlow,
  type Edge,
  type Node,
  type NodeProps,
} from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import { Key, Table2 } from 'lucide-react';
import { useMemo } from 'react';
import { useI18n } from '../../lib/i18n';
import { useTheme } from '../../lib/theme';
import type { ParsedDomainPreview, ParsedEntity } from '../../lib/yamlParser';

interface EntityNodeData extends Record<string, unknown> {
  entity: ParsedEntity;
  isSelected: boolean;
  isExternal?: boolean;
  pkLabel: string;
  dimsLabel: string;
  metricsLabel: string;
}

type EntityFlowNode = Node<EntityNodeData, 'entityNode'>;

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

function EntityCardNode({ data }: NodeProps<EntityFlowNode>) {
  const { entity, isSelected, isExternal, pkLabel, dimsLabel, metricsLabel } = data;
  const sourceLabel = entity.physicalTable ?? entity.virtualView ?? (isExternal ? 'external' : '—');

  return (
    <div
      data-testid={`graph-entity-node-${entity.name}`}
      className={`min-w-[235px] max-w-[270px] rounded-lg border px-3.5 py-2.5 shadow-sm transition-colors ${
        isSelected
          ? 'border-[var(--sl-accent)] ring-2 ring-[var(--sl-accent)]/25 bg-[var(--sl-surface)]'
          : isExternal
            ? 'border-dashed border-[var(--sl-border-strong)] bg-[var(--sl-bg)] opacity-85'
            : 'border-[var(--sl-border-strong)] bg-[var(--sl-surface)] hover:border-[var(--sl-accent)]'
      }`}
    >
      <Handle
        type="target"
        position={Position.Left}
        className="!w-2 !h-2 !bg-[var(--sl-accent)] !border-0"
      />
      <Handle
        type="source"
        position={Position.Right}
        className="!w-2 !h-2 !bg-[var(--sl-accent)] !border-0"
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
        {entity.relationships.length > 0 && (
          <span className="font-mono text-[10px] px-1.5 py-0.5 rounded bg-[var(--sl-accent-soft)] text-[var(--sl-accent)] shrink-0">
            {entity.relationships.length} rel
          </span>
        )}
      </div>

      <div className="mt-1.5 flex items-center gap-1 text-[10px] font-mono text-[var(--sl-ink-subtle)] truncate">
        <Table2 className="w-3 h-3 shrink-0" />
        <span className="truncate">{sourceLabel}</span>
      </div>

      <div className="mt-2 pt-2 border-t border-[var(--sl-border)] flex flex-wrap items-center gap-1.5 text-[10px] font-mono">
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
  onSelectEntity: (entityName: string) => void;
}

export function ModelGraphView({
  preview,
  selectedEntity,
  onSelectEntity,
}: ModelGraphViewProps) {
  const { t } = useI18n();
  const { theme } = useTheme();

  const pkLabel = t('models.graphPkLabel');
  const dimsLabel = t('models.graphDimsLabel');
  const metricsLabel = t('models.graphMetricsLabel');

  const { nodes, edges } = useMemo(() => {
    const entityNames = new Set(preview.entities.map((e) => e.name));
    const flowNodes: EntityFlowNode[] = preview.entities.map((entity, idx) => ({
      id: entity.name,
      type: 'entityNode',
      position: {
        x: (idx % 2) * 330 + 30,
        y: Math.floor(idx / 2) * 190 + 30,
      },
      data: {
        entity,
        isSelected: selectedEntity === entity.name,
        pkLabel,
        dimsLabel,
        metricsLabel,
      },
    }));

    // Add dashed stub nodes for any cross-domain/external target entities referenced in relationships
    let externalIdx = 0;
    for (const rel of preview.relationships) {
      if (!entityNames.has(rel.targetEntity)) {
        entityNames.add(rel.targetEntity);
        const stubEntity: ParsedEntity = {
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
          dimensions: [],
          measures: [],
          relationships: [],
          metricCount: 0,
        };
        const slotIdx = preview.entities.length + externalIdx;
        externalIdx += 1;
        flowNodes.push({
          id: rel.targetEntity,
          type: 'entityNode',
          position: {
            x: (slotIdx % 2) * 330 + 30,
            y: Math.floor(slotIdx / 2) * 190 + 30,
          },
          data: {
            entity: stubEntity,
            isSelected: selectedEntity === rel.targetEntity,
            isExternal: true,
            pkLabel,
            dimsLabel,
            metricsLabel,
          },
        });
      }
    }

    const flowEdges: Edge[] = preview.relationships.map((rel, idx) => {
      const card = formatCardinality(rel.cardinality);
      const joinSuffix = rel.joinOn ? ` · ${rel.joinOn}` : '';
      return {
        id: `${rel.sourceEntity}->${rel.targetEntity}:${rel.name}:${idx}`,
        source: rel.sourceEntity,
        target: rel.targetEntity,
        label: `${card} · ${rel.name}${joinSuffix}`,
        animated: rel.isDefault,
        markerEnd: {
          type: MarkerType.ArrowClosed,
          width: 16,
          height: 16,
        },
        style: {
          stroke: 'var(--sl-accent)',
          strokeWidth: 1.5,
        },
        labelStyle: {
          fontSize: 10,
          fontFamily: '"JetBrains Mono", monospace',
          fill: 'var(--sl-ink)',
        },
        labelBgStyle: {
          fill: 'var(--sl-surface)',
          fillOpacity: 0.92,
        },
      };
    });

    return { nodes: flowNodes, edges: flowEdges };
  }, [preview.entities, preview.relationships, selectedEntity, pkLabel, dimsLabel, metricsLabel]);

  if (preview.parseError) {
    return (
      <div
        data-testid="model-graph-parse-error"
        className="h-[460px] flex flex-col items-center justify-center p-6 text-center space-y-2"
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

  if (nodes.length === 0) {
    return (
      <div
        data-testid="model-graph-empty"
        className="h-[460px] flex items-center justify-center p-6 text-xs font-mono text-[var(--sl-ink-subtle)]"
      >
        {t('models.graphEmpty')}
      </div>
    );
  }

  return (
    <div data-testid="model-graph-view" className="h-[460px] w-full relative">
      <div className="absolute top-2.5 right-2.5 z-10 flex items-center gap-2 px-2 py-1 rounded border border-[var(--sl-border)] bg-[var(--sl-surface)]/90 font-mono text-[10px] text-[var(--sl-ink-muted)]">
        <span>
          {t('models.inspectorEntities')}: {preview.entities.length}
        </span>
        <span>·</span>
        <span>
          {t('models.graphRelationshipsCount')}: {edges.length}
        </span>
      </div>
      <ReactFlow
        nodes={nodes}
        edges={edges}
        nodeTypes={nodeTypes}
        colorMode={theme}
        fitView
        fitViewOptions={{ padding: 0.2 }}
        onNodeClick={(_event, node) => {
          onSelectEntity(node.id);
        }}
        proOptions={{ hideAttribution: true }}
      >
        <Background gap={20} size={1} />
        <Controls showInteractive={false} />
      </ReactFlow>
    </div>
  );
}
