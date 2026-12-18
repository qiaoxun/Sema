import { useState, type KeyboardEvent } from 'react';
import { X } from 'lucide-react';
import { useI18n } from '../../lib/i18n';

interface TagListFieldProps {
  name: string;
  label: string;
  initialValue: string[];
  hint?: string;
}

export function TagListField({ name, label, initialValue, hint }: TagListFieldProps) {
  const { t } = useI18n();
  const [items, setItems] = useState(initialValue);
  const [draft, setDraft] = useState('');

  function add(value = draft) {
    const clean = value.trim();
    if (clean && !items.includes(clean)) setItems((current) => [...current, clean]);
    setDraft('');
  }

  function handleKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === 'Enter' || event.key === ',') {
      event.preventDefault();
      add();
    }
    if (event.key === 'Backspace' && !draft && items.length) {
      setItems((current) => current.slice(0, -1));
    }
  }

  return (
    <div className="space-y-1.5 text-xs sm:col-span-2">
      <label htmlFor={`tags-${name}`} className="font-medium">{label}</label>
      <div className="flex min-h-10 flex-wrap items-center gap-1.5 rounded border border-[var(--sl-border-strong)] bg-[var(--sl-bg)] px-2 py-1.5">
        {items.map((item) => (
          <span key={item} className="inline-flex items-center gap-1 rounded bg-[var(--sl-accent-soft)] px-2 py-1 text-[var(--sl-accent)]">
            {item}
            <button type="button" aria-label={`${t('users.removeTag')} ${item}`} onClick={() => setItems((current) => current.filter((value) => value !== item))}>
              <X className="h-3 w-3" />
            </button>
          </span>
        ))}
        <input
          id={`tags-${name}`}
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          onKeyDown={handleKeyDown}
          onBlur={() => add()}
          aria-label={label}
          className="min-w-32 flex-1 bg-transparent px-1 py-1 outline-none"
        />
      </div>
      <input type="hidden" name={name} value={items.join(',')} />
      {hint && <p className="text-[var(--sl-ink-muted)]">{hint}</p>}
    </div>
  );
}
