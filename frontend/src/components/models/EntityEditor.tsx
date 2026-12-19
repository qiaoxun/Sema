import {
  ArrowLeft,
  EyeOff,
  GitFork,
  Plus,
  Save,
  ShieldAlert,
  Trash2,
} from 'lucide-react';
import { useEffect, useState, type FormEvent } from 'react';
import { useI18n } from '../../lib/i18n';
import type {
  DimensionInput,
  EntityPatchInput,
  FieldDataType,
  MeasureInput,
  ParsedEntity,
  ParsedRelationship,
  RelationshipInput,
} from '../../lib/yamlParser';
import { suggestRelationshipName } from '../../lib/yamlParser';
import type { SelectedRelationshipKey } from './ModelGraphView';

interface EntityEditorProps {
  entity: ParsedEntity;
  allEntities: ParsedEntity[];
  onSaveEntity: (entityName: string, patch: EntityPatchInput) => void;
  onRemoveEntity: (entityName: string) => void;
  onSelectRelationship: (rel: SelectedRelationshipKey) => void;
  onCreateRelationship: (sourceEntity: string, input: RelationshipInput) => void;
  onBackToOverview: () => void;
}

const DIM_TYPES: FieldDataType[] = [
  'string',
  'date',
  'datetime',
  'timestamptz',
  'integer',
  'decimal',
  'boolean',
];

function toDimensionInputs(entity: ParsedEntity): DimensionInput[] {
  return entity.dimensions.map((d) => ({
    name: d.name,
    column: d.column,
    type: d.type,
    description: d.description,
    hidden: d.hidden,
    allowLiveLookup: d.allowLiveLookup,
    sensitivity: d.sensitivity,
  }));
}

function toMeasureInputs(entity: ParsedEntity): MeasureInput[] {
  return entity.measures.map((m) => ({
    name: m.name,
    column: m.column,
    type: m.type,
    description: m.description,
  }));
}

export function EntityEditor({
  entity,
  allEntities,
  onSaveEntity,
  onRemoveEntity,
  onSelectRelationship,
  onCreateRelationship,
  onBackToOverview,
}: EntityEditorProps) {
  const { t } = useI18n();
  const [displayName, setDisplayName] = useState(entity.displayName ?? '');
  const [description, setDescription] = useState(entity.description ?? '');
  const [physicalTable, setPhysicalTable] = useState(entity.physicalTable ?? '');
  const [primaryKey, setPrimaryKey] = useState(entity.primaryKey);
  const [defaultTimeDimension, setDefaultTimeDimension] = useState(
    entity.defaultTimeDimension ?? '',
  );
  const [dimensions, setDimensions] = useState<DimensionInput[]>(() => toDimensionInputs(entity));
  const [measures, setMeasures] = useState<MeasureInput[]>(() => toMeasureInputs(entity));

  const [newDimName, setNewDimName] = useState('');
  const [newDimType, setNewDimType] = useState<FieldDataType>('string');
  const [newMeasName, setNewMeasName] = useState('');
  const [newMeasType, setNewMeasType] = useState<'integer' | 'decimal'>('decimal');

  const [addingRel, setAddingRel] = useState(false);
  const [relTarget, setRelTarget] = useState('');
  const [confirmDelete, setConfirmDelete] = useState(false);

  useEffect(() => {
    setDisplayName(entity.displayName ?? '');
    setDescription(entity.description ?? '');
    setPhysicalTable(entity.physicalTable ?? '');
    setPrimaryKey(entity.primaryKey);
    setDefaultTimeDimension(entity.defaultTimeDimension ?? '');
    setDimensions(toDimensionInputs(entity));
    setMeasures(toMeasureInputs(entity));
    setConfirmDelete(false);
    setAddingRel(false);
  }, [entity]);

  function buildPatch(
    override?: Partial<EntityPatchInput>,
  ): EntityPatchInput {
    return {
      displayName: (override?.displayName ?? displayName).trim() || null,
      description: (override?.description ?? description).trim() || null,
      physicalTable: (override?.physicalTable ?? physicalTable).trim() || null,
      virtualView: entity.virtualView,
      primaryKey: (override?.primaryKey ?? primaryKey).trim(),
      defaultTimeDimension: (override?.defaultTimeDimension ?? defaultTimeDimension).trim() || null,
      dimensions: override?.dimensions ?? dimensions,
      measures: override?.measures ?? measures,
    };
  }

  function handleSaveForm(e: FormEvent) {
    e.preventDefault();
    onSaveEntity(entity.name, buildPatch());
  }

  function handleToggleHidden(dimName: string) {
    const next = dimensions.map((d) =>
      d.name === dimName ? { ...d, hidden: !d.hidden } : d,
    );
    setDimensions(next);
    onSaveEntity(entity.name, buildPatch({ dimensions: next }));
  }

  function handleTogglePii(dimName: string) {
    const next = dimensions.map((d) =>
      d.name === dimName
        ? { ...d, sensitivity: d.sensitivity ? null : 'pii_mask' }
        : d,
    );
    setDimensions(next);
    onSaveEntity(entity.name, buildPatch({ dimensions: next }));
  }

  function handleChangeDimType(dimName: string, nextType: string) {
    const next = dimensions.map((d) =>
      d.name === dimName ? { ...d, type: nextType } : d,
    );
    setDimensions(next);
    onSaveEntity(entity.name, buildPatch({ dimensions: next }));
  }

  function handleDeleteDimension(dimName: string) {
    const next = dimensions.filter((d) => d.name !== dimName);
    setDimensions(next);
    onSaveEntity(entity.name, buildPatch({ dimensions: next }));
  }

  function handleAddDimension() {
    const clean = newDimName.trim();
    if (!clean || dimensions.some((d) => d.name === clean)) return;
    const next = [
      ...dimensions,
      { name: clean, column: clean, type: newDimType },
    ];
    setDimensions(next);
    setNewDimName('');
    onSaveEntity(entity.name, buildPatch({ dimensions: next }));
  }

  function handleDeleteMeasure(measName: string) {
    const next = measures.filter((m) => m.name !== measName);
    setMeasures(next);
    onSaveEntity(entity.name, buildPatch({ measures: next }));
  }

  function handleAddMeasure() {
    const clean = newMeasName.trim();
    if (!clean || measures.some((m) => m.name === clean)) return;
    const next = [
      ...measures,
      { name: clean, column: clean, type: newMeasType },
    ];
    setMeasures(next);
    setNewMeasName('');
    onSaveEntity(entity.name, buildPatch({ measures: next }));
  }

  const otherEntities = allEntities.filter((e) => e.name !== entity.name);

  function handleQuickCreateRel() {
    const targetName = relTarget || otherEntities[0]?.name;
    if (!targetName) return;
    const targetEnt = allEntities.find((e) => e.name === targetName);
    const targetCol = targetEnt?.primaryKey || targetEnt?.dimensions[0]?.name || 'id';
    const guessedFk =
      dimensions.find((d) => d.name === targetCol)?.name ||
      dimensions.find((d) => d.name.endsWith('_id'))?.name ||
      targetCol;
    const relName = suggestRelationshipName(entity, targetName);
    onCreateRelationship(entity.name, {
      name: relName,
      targetEntity: targetName,
      cardinality: 'many_to_one',
      joinOn: `${entity.name}.${guessedFk} = ${targetName}.${targetCol}`,
      joinType: 'left',
      isDefault: false,
      description: null,
    });
    setAddingRel(false);
  }

  return (
    <div data-testid="entity-editor" className="space-y-4">
      <div className="flex items-center justify-between gap-2 pb-2 border-b border-[var(--sl-border)]">
        <button
          type="button"
          onClick={onBackToOverview}
          className="inline-flex items-center gap-1 text-xs text-[var(--sl-ink-muted)] hover:text-[var(--sl-accent)]"
        >
          <ArrowLeft className="w-3.5 h-3.5" />
          <span>{t('models.backToAllEntities')}</span>
        </button>

        {!confirmDelete ? (
          <button
            type="button"
            data-testid="delete-entity-btn"
            onClick={() => setConfirmDelete(true)}
            className="inline-flex items-center gap-1 px-2 py-1 rounded border border-[var(--sl-border-strong)] hover:border-[var(--sl-crimson)] text-[11px] text-[var(--sl-ink-muted)] hover:text-[var(--sl-crimson)]"
          >
            <Trash2 className="w-3 h-3" />
            <span>{t('common.delete')}</span>
          </button>
        ) : (
          <div className="flex items-center gap-1.5">
            <button
              type="button"
              data-testid="confirm-delete-entity-btn"
              onClick={() => onRemoveEntity(entity.name)}
              className="px-2 py-1 rounded bg-[var(--sl-crimson)] text-white text-[11px] font-semibold"
            >
              {t('models.confirmDelete')}
            </button>
            <button
              type="button"
              onClick={() => setConfirmDelete(false)}
              className="px-2 py-1 rounded border border-[var(--sl-border-strong)] text-[11px]"
            >
              {t('common.cancel')}
            </button>
          </div>
        )}
      </div>

      {/* Entity Header & Metadata Form */}
      <form onSubmit={handleSaveForm} className="space-y-2.5">
        <div className="flex items-center justify-between gap-2">
          <div className="font-mono text-sm font-bold text-[var(--sl-ink)]">{entity.name}</div>
          <button
            type="submit"
            data-testid="save-entity-btn"
            className="inline-flex items-center gap-1 px-2.5 py-1 rounded bg-[var(--sl-accent)] hover:bg-[var(--sl-accent-hover)] text-white dark:text-[#0C1014] text-[11px] font-semibold"
          >
            <Save className="w-3 h-3" />
            <span>{t('common.save')}</span>
          </button>
        </div>

        <div className="grid grid-cols-2 gap-2">
          <div>
            <label
              htmlFor="entity-display-name"
              className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--sl-ink-subtle)] mb-0.5"
            >
              {t('models.displayNameLabel')}
            </label>
            <input
              id="entity-display-name"
              type="text"
              value={displayName}
              onChange={(e) => setDisplayName(e.target.value)}
              className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs text-[var(--sl-ink)]"
            />
          </div>

          <div>
            <label
              htmlFor="entity-physical-table"
              className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--sl-ink-subtle)] mb-0.5"
            >
              {t('models.inspectorPhysicalSource')}
            </label>
            <input
              id="entity-physical-table"
              type="text"
              value={physicalTable}
              onChange={(e) => setPhysicalTable(e.target.value)}
              className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
            />
          </div>

          <div>
            <label
              htmlFor="entity-primary-key"
              className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--sl-ink-subtle)] mb-0.5"
            >
              {t('models.inspectorPrimaryKey')}
            </label>
            <select
              id="entity-primary-key"
              value={primaryKey}
              onChange={(e) => {
                setPrimaryKey(e.target.value);
                onSaveEntity(entity.name, buildPatch({ primaryKey: e.target.value }));
              }}
              className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
            >
              <option value="">{t('common.none')}</option>
              {dimensions.map((d) => (
                <option key={d.name} value={d.name}>
                  {d.name}
                </option>
              ))}
            </select>
          </div>

          <div>
            <label
              htmlFor="entity-default-time"
              className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--sl-ink-subtle)] mb-0.5"
            >
              {t('models.inspectorDefaultTime')}
            </label>
            <select
              id="entity-default-time"
              value={defaultTimeDimension}
              onChange={(e) => {
                setDefaultTimeDimension(e.target.value);
                onSaveEntity(
                  entity.name,
                  buildPatch({ defaultTimeDimension: e.target.value || null }),
                );
              }}
              className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
            >
              <option value="">{t('common.none')}</option>
              {dimensions.map((d) => (
                <option key={d.name} value={d.name}>
                  {d.name}
                </option>
              ))}
            </select>
          </div>
        </div>

        <div>
          <label
            htmlFor="entity-description"
            className="block text-[10px] font-semibold uppercase tracking-wide text-[var(--sl-ink-subtle)] mb-0.5"
          >
            {t('models.descriptionLabel')}
          </label>
          <input
            id="entity-description"
            type="text"
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            className="w-full px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs text-[var(--sl-ink)]"
          />
        </div>
      </form>

      {/* Dimensions List */}
      <section className="space-y-2 pt-2 border-t border-[var(--sl-border)]">
        <div className="text-[10px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
          {t('models.inspectorDimensions')} ({dimensions.length})
        </div>

        <div className="space-y-1.5">
          {dimensions.map((dim) => {
            const parsedDim = entity.dimensions.find((d) => d.name === dim.name);
            return (
              <div
                key={dim.name}
                data-testid={`entity-dim-row-${dim.name}`}
                className="flex items-center justify-between gap-1.5 px-2 py-1.5 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)] text-xs font-mono"
              >
                <div className="min-w-0 flex items-center gap-1.5">
                  <span className="truncate font-semibold text-[var(--sl-ink)]">
                    {dim.name}
                  </span>
                  {parsedDim?.isPartition && (
                    <span className="px-1 py-0.2 rounded bg-[var(--sl-amber-soft)] text-[var(--sl-amber)] border border-[var(--sl-amber)]/30 text-[9px]">
                      partition
                    </span>
                  )}
                </div>

                <div className="flex items-center gap-1 shrink-0">
                  <select
                    aria-label={`${dim.name} type`}
                    value={dim.type}
                    onChange={(e) => handleChangeDimType(dim.name, e.target.value)}
                    className="px-1 py-0.5 rounded border border-[var(--sl-border)] bg-[var(--sl-surface)] text-[10px] font-mono text-[var(--sl-ink)]"
                  >
                    {DIM_TYPES.map((dt) => (
                      <option key={dt} value={dt}>
                        {dt}
                      </option>
                    ))}
                  </select>

                  <button
                    type="button"
                    aria-label={`${t('models.toggleHidden')} ${dim.name}`}
                    title={t('models.badgeHidden')}
                    onClick={() => handleToggleHidden(dim.name)}
                    className={`p-1 rounded border text-[10px] ${
                      dim.hidden
                        ? 'border-[var(--sl-border-strong)] bg-[var(--sl-surface-elevated)] text-[var(--sl-ink)]'
                        : 'border-transparent text-[var(--sl-ink-subtle)] hover:text-[var(--sl-ink)]'
                    }`}
                  >
                    <EyeOff className="w-3 h-3" />
                  </button>

                  <button
                    type="button"
                    aria-label={`${t('models.togglePii')} ${dim.name}`}
                    title={t('models.badgePiiMask')}
                    onClick={() => handleTogglePii(dim.name)}
                    className={`p-1 rounded border text-[10px] ${
                      dim.sensitivity
                        ? 'border-[var(--sl-crimson)]/40 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)]'
                        : 'border-transparent text-[var(--sl-ink-subtle)] hover:text-[var(--sl-crimson)]'
                    }`}
                  >
                    <ShieldAlert className="w-3 h-3" />
                  </button>

                  <button
                    type="button"
                    aria-label={`${t('common.delete')} ${dim.name}`}
                    onClick={() => handleDeleteDimension(dim.name)}
                    className="p-1 text-[var(--sl-ink-subtle)] hover:text-[var(--sl-crimson)]"
                  >
                    <Trash2 className="w-3 h-3" />
                  </button>
                </div>
              </div>
            );
          })}
        </div>

        {/* Add Dimension Row */}
        <div className="flex items-center gap-1.5">
          <input
            type="text"
            value={newDimName}
            onChange={(e) => setNewDimName(e.target.value)}
            placeholder={t('models.addDimPlaceholder')}
            className="flex-1 min-w-0 px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
          />
          <select
            value={newDimType}
            onChange={(e) => setNewDimType(e.target.value as FieldDataType)}
            className="px-1.5 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
          >
            {DIM_TYPES.map((dt) => (
              <option key={dt} value={dt}>
                {dt}
              </option>
            ))}
          </select>
          <button
            type="button"
            onClick={handleAddDimension}
            className="inline-flex items-center gap-0.5 px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] hover:border-[var(--sl-accent)] text-xs font-medium"
          >
            <Plus className="w-3 h-3 text-[var(--sl-accent)]" />
            <span>{t('playground.dslAddItem')}</span>
          </button>
        </div>
      </section>

      {/* Measures List */}
      <section className="space-y-2 pt-2 border-t border-[var(--sl-border)]">
        <div className="text-[10px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
          {t('models.inspectorMeasures')} ({measures.length})
        </div>

        <div className="space-y-1">
          {measures.map((meas) => (
            <div
              key={meas.name}
              className="flex items-center justify-between gap-2 px-2 py-1 rounded border border-[var(--sl-emerald)]/30 bg-[var(--sl-emerald-soft)]/50 text-xs font-mono"
            >
              <span className="text-[var(--sl-emerald)] font-semibold truncate">
                {meas.name} <span className="text-[10px] opacity-80">:{meas.type}</span>
              </span>
              <button
                type="button"
                aria-label={`${t('common.delete')} ${meas.name}`}
                onClick={() => handleDeleteMeasure(meas.name)}
                className="p-0.5 text-[var(--sl-ink-subtle)] hover:text-[var(--sl-crimson)]"
              >
                <Trash2 className="w-3 h-3" />
              </button>
            </div>
          ))}
        </div>

        <div className="flex items-center gap-1.5">
          <input
            type="text"
            value={newMeasName}
            onChange={(e) => setNewMeasName(e.target.value)}
            placeholder={t('models.addMeasPlaceholder')}
            className="flex-1 min-w-0 px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
          />
          <select
            value={newMeasType}
            onChange={(e) => setNewMeasType(e.target.value as 'integer' | 'decimal')}
            className="px-1.5 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
          >
            <option value="decimal">decimal</option>
            <option value="integer">integer</option>
          </select>
          <button
            type="button"
            onClick={handleAddMeasure}
            className="inline-flex items-center gap-0.5 px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-surface)] hover:border-[var(--sl-accent)] text-xs font-medium"
          >
            <Plus className="w-3 h-3 text-[var(--sl-accent)]" />
            <span>{t('playground.dslAddItem')}</span>
          </button>
        </div>
      </section>

      {/* Relationships List */}
      <section className="space-y-2 pt-2 border-t border-[var(--sl-border)]">
        <div className="flex items-center justify-between">
          <span className="text-[10px] font-mono uppercase tracking-wider text-[var(--sl-ink-subtle)]">
            {t('models.inspectorRelationships')} ({entity.relationships.length})
          </span>
          {otherEntities.length > 0 && (
            <button
              type="button"
              onClick={() => {
                setRelTarget(otherEntities[0].name);
                setAddingRel((prev) => !prev);
              }}
              className="inline-flex items-center gap-0.5 text-[11px] font-semibold text-[var(--sl-accent)] hover:underline"
            >
              <Plus className="w-3 h-3" />
              <span>{t('models.addRelationship')}</span>
            </button>
          )}
        </div>

        {addingRel && otherEntities.length > 0 && (
          <div className="flex items-center gap-1.5 p-2 rounded border border-[var(--sl-accent)]/40 bg-[var(--sl-accent-soft)]/30">
            <select
              aria-label={t('models.relTargetLabel')}
              value={relTarget}
              onChange={(e) => setRelTarget(e.target.value)}
              className="flex-1 min-w-0 px-2 py-1 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
            >
              {otherEntities.map((other) => (
                <option key={other.name} value={other.name}>
                  → {other.name}
                </option>
              ))}
            </select>
            <button
              type="button"
              onClick={handleQuickCreateRel}
              className="px-2.5 py-1 rounded bg-[var(--sl-accent)] text-white dark:text-[#0C1014] text-xs font-semibold"
            >
              {t('common.create')}
            </button>
          </div>
        )}

        {entity.relationships.length === 0 ? (
          <div className="text-[11px] text-[var(--sl-ink-muted)]">
            {t('models.noRelationshipsHint')}
          </div>
        ) : (
          <div className="space-y-1.5">
            {entity.relationships.map((rel: ParsedRelationship) => (
              <button
                key={`${rel.name}-${rel.targetEntity}`}
                type="button"
                onClick={() =>
                  onSelectRelationship({
                    sourceEntity: entity.name,
                    targetEntity: rel.targetEntity,
                    name: rel.name,
                  })
                }
                className="w-full text-left flex items-center justify-between gap-2 px-2.5 py-1.5 rounded border border-[var(--sl-border)] bg-[var(--sl-bg)] hover:border-[var(--sl-accent)] text-xs font-mono transition-colors"
              >
                <span className="inline-flex items-center gap-1.5 min-w-0 truncate">
                  <GitFork className="w-3 h-3 text-[var(--sl-accent)] shrink-0" />
                  <span className="font-semibold text-[var(--sl-ink)]">{rel.name}</span>
                  <span className="text-[var(--sl-ink-muted)]">→ {rel.targetEntity}</span>
                </span>
                <span className="px-1.5 py-0.5 rounded bg-[var(--sl-surface)] border border-[var(--sl-border)] text-[10px] text-[var(--sl-ink-muted)] shrink-0">
                  {rel.cardinality}
                </span>
              </button>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
