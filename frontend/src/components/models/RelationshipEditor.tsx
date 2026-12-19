import { ArrowLeft, GitFork, Trash2 } from 'lucide-react';
import { useEffect, useState, type FormEvent } from 'react';
import { useI18n } from '../../lib/i18n';
import {
  parseJoinExpression,
  type JoinType,
  type ParsedEntity,
  type ParsedRelationship,
  type RelationshipCardinality,
  type RelationshipInput,
} from '../../lib/yamlParser';

interface RelationshipEditorProps {
  relationship: ParsedRelationship;
  sourceEntity: ParsedEntity | undefined;
  targetEntity: ParsedEntity | undefined;
  onSave: (
    sourceEntityName: string,
    originalMatch: { name: string; targetEntity: string },
    input: RelationshipInput,
  ) => void;
  onDelete: (sourceEntityName: string, relName: string, targetEntity: string) => void;
  onBackToEntity: (entityName: string) => void;
}

const CARDINALITIES: RelationshipCardinality[] = [
  'many_to_one',
  'one_to_one',
  'one_to_many',
  'many_to_many',
];

function collectFieldNames(entity: ParsedEntity | undefined): string[] {
  if (!entity) return [];
  const seen = new Set<string>();
  const out: string[] = [];
  if (entity.primaryKey) {
    seen.add(entity.primaryKey);
    out.push(entity.primaryKey);
  }
  for (const dim of entity.dimensions) {
    if (!seen.has(dim.name)) {
      seen.add(dim.name);
      out.push(dim.name);
    }
  }
  for (const meas of entity.measures) {
    if (!seen.has(meas.name)) {
      seen.add(meas.name);
      out.push(meas.name);
    }
  }
  return out;
}

export function RelationshipEditor({
  relationship,
  sourceEntity,
  targetEntity,
  onSave,
  onDelete,
  onBackToEntity,
}: RelationshipEditorProps) {
  const { t } = useI18n();
  const [name, setName] = useState(relationship.name);
  const [cardinality, setCardinality] = useState<string>(relationship.cardinality);
  const [joinType, setJoinType] = useState<string>(relationship.joinType || 'left');
  const [joinOn, setJoinOn] = useState(relationship.joinOn);
  const [isDefault, setIsDefault] = useState(relationship.isDefault);
  const [description, setDescription] = useState(relationship.description ?? '');
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setName(relationship.name);
    setCardinality(relationship.cardinality);
    setJoinType(relationship.joinType || 'left');
    setJoinOn(relationship.joinOn);
    setIsDefault(relationship.isDefault);
    setDescription(relationship.description ?? '');
    setError(null);
  }, [relationship]);

  const sourceFields = collectFieldNames(sourceEntity);
  const targetFields = collectFieldNames(targetEntity);
  const parsedCols = parseJoinExpression(
    joinOn,
    relationship.sourceEntity,
    relationship.targetEntity,
  );
  const selectedSourceCol = parsedCols?.sourceColumn ?? '';
  const selectedTargetCol = parsedCols?.targetColumn ?? '';

  function handleSelectJoinColumns(nextSrcCol: string, nextTgtCol: string) {
    const left = nextSrcCol || sourceFields[0] || 'id';
    const right = nextTgtCol || targetFields[0] || 'id';
    setJoinOn(`${relationship.sourceEntity}.${left} = ${relationship.targetEntity}.${right}`);
  }

  function handleSubmit(e: FormEvent) {
    e.preventDefault();
    if (!name.trim() || !joinOn.trim()) {
      setError(t('models.relValidationError'));
      return;
    }
    setError(null);
    onSave(
      relationship.sourceEntity,
      { name: relationship.name, targetEntity: relationship.targetEntity },
      {
        name: name.trim(),
        targetEntity: relationship.targetEntity,
        cardinality: cardinality as RelationshipCardinality,
        joinOn: joinOn.trim(),
        joinType: joinType as JoinType,
        isDefault,
        description: description.trim() || null,
      },
    );
  }

  return (
    <form
      data-testid="relationship-editor"
      onSubmit={handleSubmit}
      className="space-y-3.5"
    >
      <div className="flex items-center justify-between gap-2 pb-2 border-b border-[var(--sl-border)]">
        <button
          type="button"
          onClick={() => onBackToEntity(relationship.sourceEntity)}
          className="inline-flex items-center gap-1 text-xs text-[var(--sl-ink-muted)] hover:text-[var(--sl-accent)]"
        >
          <ArrowLeft className="w-3.5 h-3.5" />
          <span>{relationship.sourceEntity}</span>
        </button>

        <button
          type="button"
          data-testid="delete-relationship-btn"
          onClick={() =>
            onDelete(
              relationship.sourceEntity,
              relationship.name,
              relationship.targetEntity,
            )
          }
          className="inline-flex items-center gap-1 px-2 py-1 rounded border border-[var(--sl-crimson)]/35 bg-[var(--sl-crimson-soft)] text-[var(--sl-crimson)] text-[11px] font-semibold hover:opacity-85"
        >
          <Trash2 className="w-3 h-3" />
          <span>{t('common.delete')}</span>
        </button>
      </div>

      {/* Direction banner */}
      <div className="rounded-md border border-[var(--sl-border)] bg-[var(--sl-bg)] px-3 py-2 flex items-center gap-2 font-mono text-xs">
        <GitFork className="w-3.5 h-3.5 text-[var(--sl-accent)] shrink-0" />
        <span className="font-bold text-[var(--sl-ink)]">{relationship.sourceEntity}</span>
        <span className="text-[var(--sl-accent)]">→</span>
        <span className="font-bold text-[var(--sl-ink)]">{relationship.targetEntity}</span>
      </div>

      <div>
        <label
          htmlFor="rel-name-input"
          className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
        >
          {t('models.relNameLabel')}
        </label>
        <input
          id="rel-name-input"
          type="text"
          value={name}
          onChange={(e) => setName(e.target.value)}
          className="w-full px-2.5 py-1.5 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
        />
      </div>

      <div className="grid grid-cols-2 gap-2.5">
        <div>
          <label
            htmlFor="rel-cardinality-select"
            className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
          >
            {t('models.relCardinalityLabel')}
          </label>
          <select
            id="rel-cardinality-select"
            value={cardinality}
            onChange={(e) => setCardinality(e.target.value)}
            className="w-full px-2.5 py-1.5 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
          >
            {CARDINALITIES.map((card) => (
              <option key={card} value={card}>
                {card}
              </option>
            ))}
          </select>
        </div>

        <div>
          <label
            htmlFor="rel-join-type-select"
            className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
          >
            {t('models.relJoinTypeLabel')}
          </label>
          <select
            id="rel-join-type-select"
            value={joinType}
            onChange={(e) => setJoinType(e.target.value)}
            className="w-full px-2.5 py-1.5 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
          >
            <option value="left">left</option>
            <option value="inner">inner</option>
          </select>
        </div>
      </div>

      {/* Visual Column Join Picker */}
      {(sourceFields.length > 0 || targetFields.length > 0) && (
        <div className="grid grid-cols-2 gap-2.5">
          <div>
            <label
              htmlFor="rel-source-col-select"
              className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1 truncate"
            >
              {relationship.sourceEntity} {t('models.relColumnLabel')}
            </label>
            <select
              id="rel-source-col-select"
              value={selectedSourceCol}
              onChange={(e) => handleSelectJoinColumns(e.target.value, selectedTargetCol)}
              className="w-full px-2 py-1.5 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
            >
              <option value="">{t('models.relSelectColumn')}</option>
              {sourceFields.map((col) => (
                <option key={col} value={col}>
                  {col}
                </option>
              ))}
            </select>
          </div>

          <div>
            <label
              htmlFor="rel-target-col-select"
              className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1 truncate"
            >
              {relationship.targetEntity} {t('models.relColumnLabel')}
            </label>
            <select
              id="rel-target-col-select"
              value={selectedTargetCol}
              onChange={(e) => handleSelectJoinColumns(selectedSourceCol, e.target.value)}
              className="w-full px-2 py-1.5 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
            >
              <option value="">{t('models.relSelectColumn')}</option>
              {targetFields.map((col) => (
                <option key={col} value={col}>
                  {col}
                </option>
              ))}
            </select>
          </div>
        </div>
      )}

      <div>
        <label
          htmlFor="rel-join-on-input"
          className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
        >
          {t('models.relJoinOnLabel')}
        </label>
        <input
          id="rel-join-on-input"
          type="text"
          value={joinOn}
          onChange={(e) => setJoinOn(e.target.value)}
          placeholder={`${relationship.sourceEntity}.fk_id = ${relationship.targetEntity}.id`}
          className="w-full px-2.5 py-1.5 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs font-mono text-[var(--sl-ink)]"
        />
      </div>

      <label className="flex items-center gap-2 text-xs text-[var(--sl-ink)] cursor-pointer select-none">
        <input
          type="checkbox"
          checked={isDefault}
          onChange={(e) => setIsDefault(e.target.checked)}
          className="rounded border-[var(--sl-border-strong)]"
        />
        <span>{t('models.relDefaultPathLabel')}</span>
      </label>

      <div>
        <label
          htmlFor="rel-description-input"
          className="block text-[11px] font-semibold uppercase tracking-wide text-[var(--sl-ink-muted)] mb-1"
        >
          {t('models.descriptionLabel')}
        </label>
        <input
          id="rel-description-input"
          type="text"
          value={description}
          onChange={(e) => setDescription(e.target.value)}
          className="w-full px-2.5 py-1.5 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] text-xs text-[var(--sl-ink)]"
        />
      </div>

      {error && (
        <div role="alert" className="text-xs font-mono text-[var(--sl-crimson)]">
          {error}
        </div>
      )}

      <button
        type="submit"
        data-testid="save-relationship-btn"
        className="w-full py-1.5 rounded-md bg-[var(--sl-accent)] hover:bg-[var(--sl-accent-hover)] text-white dark:text-[#0C1014] text-xs font-semibold transition-colors"
      >
        {t('models.relSaveButton')}
      </button>
    </form>
  );
}
